#!/usr/bin/env python3
"""Painel Comercial Afogados — dashboard, histórico diário e gestão de vendedores."""
from __future__ import annotations
import base64, copy, csv, hmac, html, io, json, os, re, tempfile, time, unicodedata, uuid, zipfile
from datetime import date, datetime, timedelta
from zoneinfo import ZoneInfo
from pathlib import Path
from xml.etree import ElementTree as ET

from PIL import Image, ImageDraw, ImageFont

from gerar_painel import ROOT, build_sheets, summarize as _summarize_uncached, tier_value, write_xlsx, month_weeks, month_weeks
from painel_persistence import (
    RemotePersistenceError,
    configure_remote_persistence,
    load_remote_payload,
    remote_persistence_enabled,
    save_remote_payload,
)

NS={"m":"http://schemas.openxmlformats.org/spreadsheetml/2006/main","r":"http://schemas.openxmlformats.org/officeDocument/2006/relationships"}
PUBLISHED_PATH=Path(os.environ.get("PAINEL_DATA_PATH",ROOT/"data"/"dados_publicados.json"))
BASE_SELLER_DEFAULTS=[]
RECIFE_TZ=ZoneInfo("America/Recife")

# O resumo comercial é puro: cachear por conteúdo dos dados e configurações
# evita repetir os cálculos completos a cada interação do Streamlit.
_SUMMARY_CACHE_FUNCTION = None


def summarize(rows, cfg):
    global _SUMMARY_CACHE_FUNCTION
    if _SUMMARY_CACHE_FUNCTION is None:
        import streamlit as st

        @st.cache_data(ttl=120, max_entries=32, show_spinner=False)
        def _cached_summary(data_rows, config):
            return _summarize_uncached(data_rows, config)

        _SUMMARY_CACHE_FUNCTION = _cached_summary
    return _SUMMARY_CACHE_FUNCTION(rows, cfg)
ALIASES={
 "data_venda":("data venda","data da venda","data","dt venda","criado em","data cadastro"),
 "vendedor":("vendedor","colaborador","consultor","nome vendedor","usuario","responsavel"),
 "setor":("setor","equipe","canal","franquia"),
 "categoria":("categoria","tipo vendedor","perfil"),
 "neoenergia":("nome","neoenergia","neoenergia celpe","produto","prospeccao","prospeccao produto","convenio","meio"),
 "adimplencia_m2":("adimplencia m2","m2","pago m2","status m2","adimplencia"),
 "status":("status","situacao","estado"),
 "id_venda":("id venda","id","codigo","numero","proposta","matricula")
}

def normalize_text(value):
    text=unicodedata.normalize("NFKD",str(value or "")).encode("ascii","ignore").decode().lower()
    return re.sub(r"[^a-z0-9]+"," ",text).strip()

def detect_columns(headers):
    normalized={normalize_text(h):h for h in headers if h is not None}; result={}
    for target,aliases in ALIASES.items():
        for alias in aliases:
            if normalize_text(alias) in normalized:
                result[target]=normalized[normalize_text(alias)]; break
        if target not in result:
            for key,original in normalized.items():
                if any(len(normalize_text(a))>3 and normalize_text(a) in key for a in aliases):
                    result[target]=original; break
    if not {"data_venda","vendedor"}<=result.keys():
        raise ValueError("Não foi possível identificar as colunas de data e vendedor.")
    return result

def excel_date(value):
    if isinstance(value,(int,float)) or (str(value).replace(".","",1).isdigit() and float(value)>1000):
        return (date(1899,12,30)+timedelta(days=int(float(value)))).isoformat()
    text=str(value).strip()
    for fmt in ("%Y-%m-%d","%d/%m/%Y","%d-%m-%Y","%Y-%m-%d %H:%M:%S","%d/%m/%Y %H:%M"):
        try:return datetime.strptime(text,fmt).date().isoformat()
        except ValueError:pass
    raise ValueError(f"Data inválida: {text}")

def rows_from_csv(data):
    text=data.decode("utf-8-sig",errors="replace")
    try:dialect=csv.Sniffer().sniff(text[:4096],delimiters=",;\t|")
    except csv.Error:dialect=csv.excel
    return list(csv.DictReader(io.StringIO(text),dialect=dialect))

def _xlsx_sheets(data):
    with zipfile.ZipFile(io.BytesIO(data)) as z:
        shared=[]
        if "xl/sharedStrings.xml" in z.namelist():
            root=ET.fromstring(z.read("xl/sharedStrings.xml"))
            shared=["".join(x.text or "" for x in si.iterfind(".//m:t",NS)) for si in root.findall("m:si",NS)]
        workbook=ET.fromstring(z.read("xl/workbook.xml"))
        relroot=ET.fromstring(z.read("xl/_rels/workbook.xml.rels"))
        rels={x.attrib["Id"]:x.attrib["Target"] for x in relroot}
        for sheet in workbook.findall(".//m:sheet",NS):
            target=rels[sheet.attrib[f"{{{NS['r']}}}id"]]
            path=target.lstrip("/"); path=path if path.startswith("xl/") else "xl/"+path
            root=ET.fromstring(z.read(path)); table=[]
            for row in root.findall(".//m:sheetData/m:row",NS):
                values={}
                for cell in row.findall("m:c",NS):
                    letters=re.match(r"[A-Z]+",cell.attrib["r"]).group(); idx=0
                    for ch in letters:idx=idx*26+ord(ch)-64
                    typ=cell.attrib.get("t"); value=""
                    if typ=="inlineStr":value="".join(x.text or "" for x in cell.findall(".//m:t",NS))
                    else:
                        node=cell.find("m:v",NS); value=node.text if node is not None else ""
                        if typ=="s" and value:value=shared[int(value)]
                    values[idx-1]=value
                if values:table.append([values.get(i,"") for i in range(max(values)+1)])
            yield sheet.attrib["name"],table

def rows_from_xlsx(data):
    best=None
    for _,table in _xlsx_sheets(data):
        for index,row in enumerate(table[:30]):
            try:mapping=detect_columns(row)
            except ValueError:continue
            candidate=(len(mapping),row,table[index+1:])
            if best is None or candidate[0]>best[0]:best=candidate
    if not best:raise ValueError("Nenhuma aba de vendas reconhecida no XLSX.")
    _,headers,body=best
    return [{str(headers[i]):row[i] if i<len(row) else "" for i in range(len(headers)) if str(headers[i]).strip()} for row in body if any(str(x).strip() for x in row)]

def canonicalize(raw_rows,base_config):
    if not raw_rows:raise ValueError("O relatório está vazio.")
    mapping=detect_columns(raw_rows[0].keys()); output=[]; seen=set()
    valid={normalize_text(x) for x in base_config["status_validos"]}
    for number,row in enumerate(raw_rows,1):
        try:day=excel_date(row.get(mapping["data_venda"],""))
        except ValueError:continue
        seller=str(row.get(mapping["vendedor"],"")).strip()
        if not seller:continue
        product=str(row.get(mapping.get("neoenergia",""),""))
        status=str(row.get(mapping.get("status",""),"Aprovada") or "Aprovada")
        identifier=str(row.get(mapping.get("id_venda",""),"") or f"UPLOAD-{day}-{seller}-{number}")
        if identifier in seen or normalize_text(status) not in valid:continue
        seen.add(identifier)
        output.append({
            "data_venda":datetime.strptime(day,"%Y-%m-%d").date(),
            "vendedor":seller,
            "setor":str(row.get(mapping.get("setor",""),"NÃO INFORMADO") or "NÃO INFORMADO"),
            "categoria":str(row.get(mapping.get("categoria",""),"Vendedor") or "Vendedor"),
            "neoenergia":"Sim" if "neoenergia celpe" in normalize_text(product) or normalize_text(product) in ("neoenergia","sim","1","true") else "Não",
            "adimplencia_m2":str(row.get(mapping.get("adimplencia_m2",""),"0") or "0"),
            "status":status,"id_venda":identifier})
    if not output:raise ValueError("Nenhuma venda válida após filtros de status e duplicidade.")
    return output,mapping

def merge_registry(base,current):
    # A planilha importada é a fonte de verdade para a existência de vendedores.
    # Não reintroduzir vendedores pré-cadastrados do config base na operação diária.
    # As configurações administrativas já persistidas continuam sendo preservadas.
    cfg=copy.deepcopy(current or base)
    if current is not None:
        cfg["vendedores"]=copy.deepcopy(current.get("vendedores",[]))
    # Migração de compatibilidade: versões anteriores podiam deixar um vendedor
    # ATIVO com categoria "Canal Nacional". Nesse estado ele ficava invisível no
    # ranking porque a elegibilidade exige vendedor ativo + franquia + categoria local.
    # Se o gestor marcou o vendedor para exibir no Dashboard/Ranking, essa intenção
    # administrativa prevalece e o cadastro é normalizado como vendedor da franquia.
    for seller in cfg.get("vendedores",[]):
        if seller.get("ativo",False):
            seller["pertence_franquia"]=True
            if normalize_text(seller.get("categoria")) in {"canal nacional",""}:
                seller["categoria"]="Vendedor"
    return cfg

def prepare_config(base,rows,month,year):
    cfg=copy.deepcopy(base); cfg["mes"],cfg["ano"]=month,year
    existing={normalize_text(x["vendedor"]):x for x in cfg.get("vendedores",[])}; sellers=[]

    # Um mesmo vendedor pode chegar do sistema com diferenças de caixa, acento
    # ou espaços. A configuração precisa ter UMA identidade por nome normalizado.
    grouped={}
    for row in rows:
        key=normalize_text(row.get("vendedor",""))
        if not key:continue
        grouped.setdefault(key,[]).append(row)

    for key in sorted(grouped):
        group=grouped[key]
        sample=group[0]
        previous=existing.get(key,{})
        # Se já existe cadastro, preserva o nome oficial cadastrado; caso contrário
        # usa a grafia mais frequente recebida no relatório.
        if previous.get("vendedor"):
            name=previous["vendedor"]
        else:
            variants={}
            for item in group:
                raw=str(item.get("vendedor","")).strip()
                variants[raw]=variants.get(raw,0)+1
            name=max(variants,key=lambda value:(variants[value],len(value)))
        inferred=next((label for label in ("Website","ADM","Freelance") if normalize_text(label) in key),sample["categoria"])
        registered=bool(previous)
        # Vendedor novo nasce apenas como identificado pela planilha. As decisões
        # administrativas de equipe/visibilidade vêm depois e não filtram suas vendas.
        belongs=previous.get("pertence_franquia",False)
        category=previous.get("categoria",inferred if registered else "Vendedor")
        team_value=normalized_team(previous.get("equipe"),previous or {"setor":sample["setor"],"categoria":category})
        # Compatibilidade com cadastros antigos: quando o estado persistido foi perdido
        # em um redeploy, recuperamos somente vendedores conhecidos no config base.
        # Isso não cria vendas nem altera cálculos; apenas restaura a intenção de exibição.
        fallback_base=next((x for x in BASE_SELLER_DEFAULTS if normalize_text(x.get("vendedor"))==key),{})
        active_default=bool(fallback_base.get("ativo",False)) if not registered else False
        franchise_default=bool(fallback_base.get("pertence_franquia",False)) if not registered else False
        if not registered and fallback_base:
            belongs=franchise_default
            category=fallback_base.get("categoria",category)
            team_value=normalized_team(fallback_base.get("equipe"),fallback_base)
        sellers.append({"vendedor":name,"setor":previous.get("setor",sample["setor"]),"equipe":team_value,"categoria":category,
            "pertence_franquia":belongs,"classificado":previous.get("classificado",registered or bool(fallback_base)),"ativo":previous.get("ativo",active_default if fallback_base else registered),
            "experiencia":previous.get("experiencia",False),"meta_individual":previous.get("meta_individual",int(cfg.get("meta_padrao_vendedor",70) or 70)),
            "trabalha_sabado":previous.get("trabalha_sabado",True),"trabalha_domingo":previous.get("trabalha_domingo",False),
            "data_inicio":previous.get("data_inicio",f"{year}-01-01"),"data_desligamento":previous.get("data_desligamento",""),"folgas":previous.get("folgas",[])})
    cfg["vendedores"]=sellers; return cfg

def ensure_import_history(rows,history):
    history=[dict(x) for x in (history or [])]
    for i,h in enumerate(history):
        if not h.get("importacao_id"):
            seed=f'{h.get("data_importacao","")}|{h.get("arquivo","")}|{i}'
            h["importacao_id"]="legacy-"+str(uuid.uuid5(uuid.NAMESPACE_URL,seed))
        h.setdefault("status","Ativa")
        h.setdefault("vendedores",0)
        h.setdefault("usuario","")
    latest_by_day={}
    for i,h in enumerate(history):
        if h.get("status")=="Excluída":continue
        for day in h.get("dias",[]):latest_by_day[day]=i
    for i,h in enumerate(history):
        if h.get("status")=="Excluída":continue
        days=h.get("dias",[])
        h["status"]="Ativa" if any(latest_by_day.get(day)==i for day in days) else "Substituída"
    active_by_day={}
    for h in history:
        if h.get("status")!="Ativa":continue
        for day in h.get("dias",[]):active_by_day[day]=h["importacao_id"]
    for row in rows:
        if not row.get("importacao_id"):
            row["importacao_id"]=active_by_day.get(row["data_venda"].isoformat(),"")
    return rows,history

def mark_replaced_imports(history,imported_days):
    day_keys={d.isoformat() if hasattr(d,"isoformat") else str(d) for d in imported_days}
    for h in history:
        if h.get("status","Ativa")=="Ativa" and day_keys.intersection(set(h.get("dias",[]))):
            h["status"]="Substituída"
    return history

def merge_daily_history(current_rows,incoming_rows):
    if not incoming_rows:return current_rows,[]
    imported_days={x["data_venda"] for x in incoming_rows}
    kept=[x for x in current_rows if x["data_venda"] not in imported_days]
    dedup={}
    for row in kept+incoming_rows:dedup[str(row["id_venda"])]=row
    merged=sorted(dedup.values(),key=lambda x:(x["data_venda"],normalize_text(x["vendedor"]),str(x["id_venda"])))
    return merged,sorted(imported_days)

def serialize_row(row):
    out=dict(row); out["data_venda"]=row["data_venda"].isoformat(); return out

def _read_local_payload():
    if not PUBLISHED_PATH.exists():return None
    return json.loads(PUBLISHED_PATH.read_text(encoding="utf-8"))

def _write_local_payload(payload):
    PUBLISHED_PATH.parent.mkdir(parents=True,exist_ok=True)
    temporary=PUBLISHED_PATH.with_suffix(".tmp")
    temporary.write_text(json.dumps(payload,ensure_ascii=False),encoding="utf-8")
    temporary.replace(PUBLISHED_PATH)

def _deserialize_published_payload(base,payload):
    rows=payload.get("vendas",[])
    for row in rows:row["data_venda"]=datetime.strptime(row["data_venda"],"%Y-%m-%d").date()
    rows,history=ensure_import_history(rows,payload.get("historico_importacoes",[]))
    payload["historico_importacoes"]=history
    return rows,merge_registry(base,payload.get("config",base)),payload

def save_published(rows,cfg,source_name,history=None,updated_at=None):
    if updated_at is None:
        updated_at=datetime.now(RECIFE_TZ)
    elif updated_at.tzinfo is not None:
        updated_at=updated_at.astimezone(RECIFE_TZ)
    payload={"atualizado_em":updated_at.isoformat(timespec="seconds"),"arquivo":Path(source_name).name,
             "config":cfg,"historico_importacoes":history or [],"vendas":[serialize_row(row) for row in rows]}
    # O Supabase é a fonte permanente. O JSON local fica apenas como cache/contingência.
    try:save_remote_payload(payload)
    except RemotePersistenceError as exc:
        raise RuntimeError(f"Não foi possível salvar os dados permanentemente: {exc}") from exc
    try:_write_local_payload(payload)
    except OSError:
        # No Streamlit o disco é apenas cache. Uma falha local não invalida a
        # publicação que já foi confirmada no Supabase.
        if not remote_persistence_enabled():raise

def save_conciliation_settings(base, *, registry=None, goals=None):
    """Update only the edited Conciliação setting in the latest published state."""
    fresh_rows,fresh_cfg,metadata=load_published(base)
    if registry is not None:
        fresh_cfg["conciliacao_registry"]=copy.deepcopy(registry)
    if goals is not None:
        fresh_cfg["conciliacao_goals"]={key:int(goals[key]) for key in ("qias","changes")}
        if any(value<0 for value in fresh_cfg["conciliacao_goals"].values()):
            raise ValueError("Metas não podem ser negativas")
    save_published(fresh_rows,fresh_cfg,metadata.get("arquivo","base atual"),
                   metadata.get("historico_importacoes",[]),
                   updated_at=datetime.fromisoformat(metadata["atualizado_em"]))


def load_published(base, force_refresh=False):
    if remote_persistence_enabled():
        try:
            # Compatibilidade com wrappers de cache/instalação usados em versões
            # já carregadas pelo Streamlit, que podem expor load() sem parâmetros.
            if force_refresh:
                try:
                    payload=load_remote_payload(force_refresh=True)
                except TypeError as cache_signature_error:
                    if "force_refresh" not in str(cache_signature_error):
                        raise
                    payload=load_remote_payload()
            else:
                payload=load_remote_payload()
        except RemotePersistenceError as exc:
            raise RuntimeError(f"Não foi possível carregar os dados permanentes: {exc}") from exc
        if payload is not None:
            payload["persistencia"]="supabase"
            return _deserialize_published_payload(base,payload)
        # Migração automática: se houver um JSON da versão anterior, publica-o uma vez.
        local_payload=_read_local_payload()
        if local_payload is not None:
            save_remote_payload(local_payload)
            local_payload["persistencia"]="supabase"
            return _deserialize_published_payload(base,local_payload)
    payload=_read_local_payload()
    if payload is not None:return _deserialize_published_payload(base,payload)
    raw=rows_from_csv((ROOT/"dados_exemplo.csv").read_bytes()); rows,_=canonicalize(raw,base); cfg=prepare_config(base,rows,base["mes"],base["ano"])
    return rows,cfg,{"atualizado_em":datetime.now().isoformat(timespec="seconds"),"arquivo":"dados_exemplo.csv","demonstracao":True,"historico_importacoes":[]}

TEAM_OPTIONS=("Equipe Interna","Equipe Externa","Outros Canais")

def normalized_team(value, seller=None):
    raw=normalize_text(value)
    canonical={normalize_text(x):x for x in TEAM_OPTIONS}
    if raw in canonical:return canonical[raw]
    legacy=normalize_text((seller or {}).get("setor",value))
    category=normalize_text((seller or {}).get("categoria",""))
    combined=f"{legacy} {category}"
    if any(token in combined for token in ("pap","extern","porta a porta")):return "Equipe Externa"
    if any(token in combined for token in ("adm","website","freelance","canal nacional")):return "Outros Canais"
    return "Equipe Interna"

def apply_team_labels(summary,cfg):
    registry={normalize_text(x.get("vendedor")):x for x in cfg.get("vendedores",[])}
    for item in summary:
        seller=registry.get(normalize_text(item.get("vendedor")),{})
        item["equipe"]=normalized_team(seller.get("equipe"),seller)
    return summary

def team_sales_totals(summary,cfg):
    """Soma vendas por equipe usando a configuração gerencial, inclusive vendedores ocultos."""
    registry={normalize_text(x.get("vendedor")):x for x in cfg.get("vendedores",[])}
    totals={"Equipe Interna":0,"Equipe Externa":0}
    excluded={"website","adm","freelance","canal nacional"}
    for item in summary:
        seller=registry.get(normalize_text(item.get("vendedor")),{})
        if not seller.get("pertence_franquia",False):
            continue
        if normalize_text(seller.get("categoria",item.get("categoria",""))) in excluded:
            continue
        team=normalized_team(seller.get("equipe"),seller)
        if team in totals:
            totals[team]+=int(item.get("vendas",0) or 0)
    return totals

def performance(media):
    media=float(media or 0)
    if media>=2.0:return "Azul","#0891B2","cyan"
    if media>=1.5:return "Verde","#16A34A","green"
    if media>=1.0:return "Amarelo","#F59E0B","yellow"
    return "Vermelho","#DC2626","red"

def money(value):return f"R$ {value:,.2f}".replace(",","X").replace(".",",").replace("X",".")
def pct(value):return f"{value:.1%}".replace(".",",")
FIXED_DASHBOARD_USERS={
    "Amilton Lins":("amilton lins","hamilton lins"),
    "Sheyla Santos":("sheyla santos","sheila santos"),
    "Joice Larissa":("joice larissa","joyce larissa"),
    "Rafael Salgado":("rafael salgado","raphael salgado"),
}

def first_name(value):
    return str(value or "").strip().split()[0] if str(value or "").strip() else ""

def first_two_names(value):
    parts=str(value or "").strip().split()
    return " ".join(parts[:2]) if len(parts)>=2 else ""

def authorized_dashboard_users(cfg):
    identities={}
    for display,aliases in FIXED_DASHBOARD_USERS.items():
        for alias in aliases:
            identities[normalize_text(alias)]={"display":display,"full":display,"fixed":True}
    for seller in cfg.get("vendedores",[]):
        if not seller.get("ativo",False):continue
        full=str(seller.get("vendedor","")).strip()
        key=normalize_text(first_two_names(full))
        if not key:continue
        identities.setdefault(key,{"display":first_two_names(full),"full":full,"fixed":False})
    return identities

def authenticate_dashboard_name(cfg,provided_first,provided_full=""):
    candidate=(provided_full or provided_first or "").strip()
    key=normalize_text(first_two_names(candidate))
    if not key:return None,"invalid"
    selected=authorized_dashboard_users(cfg).get(key)
    return (selected["display"],"ok") if selected else (None,"invalid")

def is_mobile_client(st):
    try:
        ua=str(st.context.headers.get("User-Agent","")).lower()
    except Exception:
        return False
    return any(token in ua for token in ("iphone","ipad","ipod","android","mobile"))

def auth_signing_key(st):
    try:
        key=str(st.secrets.get("DASHBOARD_AUTH_KEY","") or st.secrets.get("GESTOR_SENHA",""))
    except Exception:
        key=os.environ.get("DASHBOARD_AUTH_KEY","") or os.environ.get("GESTOR_SENHA","")
    return key

def issue_dashboard_token(st,user):
    key=auth_signing_key(st)
    if not key:return ""
    expiry=int(time.time())+12*60*60
    payload=f"{user}|{expiry}"
    sig=hmac.new(key.encode("utf-8"),payload.encode("utf-8"),"sha256").hexdigest()
    raw=f"{payload}|{sig}".encode("utf-8")
    return base64.urlsafe_b64encode(raw).decode("ascii").rstrip("=")

def validate_dashboard_token(st,cfg,token):
    key=auth_signing_key(st)
    if not key or not token:return None
    try:
        padded=str(token)+"="*((4-len(str(token))%4)%4)
        raw=base64.urlsafe_b64decode(padded.encode("ascii")).decode("utf-8")
        user,expiry_text,sig=raw.rsplit("|",2)
        if int(expiry_text)<int(time.time()):return None
        payload=f"{user}|{expiry_text}"
        expected=hmac.new(key.encode("utf-8"),payload.encode("utf-8"),"sha256").hexdigest()
        if not hmac.compare_digest(sig,expected):return None
        allowed={normalize_text(x["display"]) for x in authorized_dashboard_users(cfg).values()}
        return user if normalize_text(user) in allowed else None
    except Exception:
        return None

def validate_xlsx_bytes(data,required_sheet=None):
    if not data:raise ValueError("Arquivo XLSX vazio.")
    try:
        with zipfile.ZipFile(io.BytesIO(data)) as archive:
            if archive.testzip() is not None:raise ValueError("Estrutura ZIP do XLSX inválida.")
            names=set(archive.namelist())
            for required in ("[Content_Types].xml","xl/workbook.xml","xl/_rels/workbook.xml.rels"):
                if required not in names:raise ValueError(f"Componente XLSX ausente: {required}")
            ET.fromstring(archive.read("xl/workbook.xml"))
        sheets=list(_xlsx_sheets(data))
        if not sheets:raise ValueError("O XLSX não contém planilhas legíveis.")
        if required_sheet and required_sheet not in {name for name,_ in sheets}:raise ValueError(f"A aba {required_sheet} não foi encontrada no XLSX.")
    except (zipfile.BadZipFile,ET.ParseError,KeyError,IndexError,ValueError) as exc:
        if isinstance(exc,ValueError):raise
        raise ValueError(f"XLSX inválido: {exc}") from exc
    return True

def general_report_display(team):
    display=[]
    for item in sorted(team,key=lambda z:(z["vendas"],z["projecao"]),reverse=True):
        display.append(item|{
            "media":f'{item["media"]:.2f}',
            "meta_pct":pct(item["projecao"]/40),
            "neo_pct_fmt":pct(item["neo_pct"]),
            "base_fmt":money(item["base"]),
            "proj_fmt":money(item["comissao_proj"]),
            "adim_proj_fmt":money(item["bonus_adim_proj"]),
            "premio_fmt":money(item["premio_total"]),
            "total_proj_fmt":money(item["total_variavel_proj"]),
            "neo_faltam_14":max(0,14-int(item.get("neo",0) or 0))})
    return display

def general_report_xlsx_bytes(team,all_days):
    """Gera XLSX padrão e validável pelo Microsoft Excel."""
    from openpyxl import Workbook, load_workbook
    from openpyxl.styles import Font, PatternFill, Alignment
    from openpyxl.utils import get_column_letter
    output=io.BytesIO()
    wb=Workbook()
    ws=wb.active
    ws.title="RELATORIO GERAL"
    headers=["EQUIPE","VENDEDOR","TOTAL","PROJEÇÃO","MÉDIA","ZEROS","% META","NEO","% NEO","PREMIAÇÃO ATUAL","PREMIAÇÃO PROJETADA","BÔNUS (SE) 100% ADIM","SEMANAIS","TOTAL VAR. PROJ."]+[str(d.day) for d in all_days]
    ws.append(headers)
    for cell in ws[1]:
        cell.fill=PatternFill("solid",fgColor="0F172A")
        cell.font=Font(color="FFFFFF",bold=True)
        cell.alignment=Alignment(horizontal="center")
    for item in sorted(team,key=lambda z:(z["vendas"],z["projecao"]),reverse=True):
        meta_pct=item["projecao"]/40
        values=[item.get("equipe",""),item.get("vendedor",""),int(item.get("vendas",0) or 0),int(item.get("projecao",0) or 0),float(item.get("media",0) or 0),int(item.get("zeros",0) or 0),meta_pct,int(item.get("neo",0) or 0),float(item.get("neo_pct",0) or 0),float(item.get("base",0) or 0),float(item.get("comissao_proj",0) or 0),float(item.get("bonus_adim_proj",0) or 0),float(item.get("premio_total",0) or 0),float(item.get("total_variavel_proj",0) or 0)]
        elapsed_days=item.get("dias_decorridos",set())
        daily=item.get("diario",{})
        for d in all_days:
            values.append(int(daily.get(d.day,0) or 0) if d.day in elapsed_days else None)
        ws.append(values)
    ws.freeze_panes="A2"
    ws.auto_filter.ref=ws.dimensions
    ws.column_dimensions["A"].width=18
    ws.column_dimensions["B"].width=34
    for col in range(3,16):ws.column_dimensions[get_column_letter(col)].width=18
    for col in range(16,16+len(all_days)):ws.column_dimensions[get_column_letter(col)].width=5
    for row in ws.iter_rows(min_row=2):
        row[6].number_format='0.0%'
        row[8].number_format='0.0%'
        for idx in range(9,15):row[idx].number_format='R$ #,##0.00'
    wb.save(output)
    data=output.getvalue()
    load_workbook(io.BytesIO(data),read_only=True,data_only=True).close()
    return data

def render_general_report(st,team,rows,cfg,summary,all_days,elapsed,official,color):
    st.markdown('<div class="section">Relatório geral da equipe</div>',unsafe_allow_html=True)
    cols=[("equipe","EQUIPE"),("vendedor","VENDEDOR"),("vendas","TOTAL"),("projecao","PROJEÇÃO"),("media","MÉDIA"),("zeros","ZEROS"),("meta_pct","% META"),("neo","NEO"),("neo_pct_fmt","% NEO"),("base_fmt","PREMIAÇÃO ATUAL"),("proj_fmt","PREMIAÇÃO PROJETADA"),("neo_faltam_14","FALTAM PARA 14 NEO"),("adim_proj_fmt","BÔNUS (SE) 100% ADIM"),("premio_fmt","SEMANAIS"),("total_proj_fmt","TOTAL VAR. PROJ.")]+[(d.day,str(d.day)) for d in all_days]
    display=general_report_display(team)
    st.markdown(table_html(display,cols,color,True),unsafe_allow_html=True)

def manager_password(st):
    try:return str(st.secrets["GESTOR_SENHA"])
    except (KeyError,FileNotFoundError):return os.environ.get("GESTOR_SENHA","")
def card(label,value,tone="cyan",sub=""):return f'<div class="metric {tone}"><span>{html.escape(label)}</span><strong>{html.escape(str(value))}</strong><small>{html.escape(sub)}</small></div>'
def cards(st,items,columns=4):
    cols=st.columns(columns)
    for i,item in enumerate(items):cols[i%columns].markdown(card(*item),unsafe_allow_html=True)
def regular(summary):return [x for x in summary if x.get("elegivel_individual",True)]
def channel_name(item):
    if not item.get("pertence_franquia",True) or normalize_text(item.get("categoria"))=="canal nacional":return "CANAL NACIONAL"
    category=normalize_text(item.get("categoria"))
    if category in {"website","adm","freelance"}:return category.upper()
    return "VENDEDORES FRANQUIA"

def table_html(records,columns,row_color=None,daily=False):
    heads="".join(f"<th>{html.escape(str(label))}</th>" for _,label in columns); body=[]
    for rec in records:
        color=row_color(rec) if row_color else "#fff"; cells=[]
        for key,_ in columns:
            value=rec.get(key,""); style=""
            if key=="vendedor" and row_color:style=f"background:{color};color:white;font-weight:900"
            if daily and isinstance(key,int):
                elapsed=rec.get("dias_decorridos",set()); scheduled=rec.get("dias_agendados",set()); diario=rec.get("diario",{})
                if key not in elapsed:style="background:#F1F5F9;color:#94A3B8"; value=""
                elif key in scheduled and diario.get(key,0)==0:style="background:#FEE2E2;color:#B91C1C;font-weight:800"; value=0
                elif diario.get(key,0)>=3:style="background:#CFFAFE;color:#155E75;font-weight:800"; value=diario.get(key,0)
                else:value=diario.get(key,0)
            cells.append(f'<td style="{style}">{html.escape(str(value))}</td>')
        body.append(f'<tr>{"".join(cells)}</tr>')
    return f'<div class="table-wrap"><table class="report"><thead><tr>{heads}</tr></thead><tbody>{"".join(body)}</tbody></table></div>'

def executive_kpis_html(cfg,total,projection,neo,team):
    meta=cfg["meta_empresa"]
    ating=total/meta if meta else 0
    faltam=max(0,meta-total)
    neo_pct=neo/total if total else 0
    return (
        '<div class="exec-compact-grid">'
        '<div class="exec-compact-card exec-performance">'
        '<div class="exec-compact-title">DESEMPENHO DE VENDAS</div>'
        '<div class="exec-performance-values">'
        f'<div class="exec-main-value"><small>REALIZADAS</small><strong>{total}</strong></div>'
        f'<div><small>PROJEÇÃO</small><strong>{projection}</strong></div>'
        f'<div><small>% DA META</small><strong>{pct(ating)}</strong></div>'
        '</div></div>'
        '<div class="exec-compact-card exec-goal">'
        '<div class="exec-compact-title">METAS DO MÊS</div>'
        '<div class="exec-pair-values">'
        f'<div><small>META</small><strong>{meta}</strong></div>'
        f'<div><small>FALTAM</small><strong>{faltam}</strong></div>'
        '</div></div>'
        '<div class="exec-compact-card exec-energy">'
        '<div class="exec-compact-title">NEOENERGIA</div>'
        '<div class="exec-pair-values">'
        f'<div><small>VENDAS</small><strong>{neo}</strong></div>'
        f'<div><small>% NEO</small><strong>{pct(neo_pct)}</strong></div>'
        '</div></div>'
        '</div>'
    )

def performance_summary_html(counts):
    items=[
        ("Azul",counts.get("Azul",0),"#0891B2"),
        ("Verde",counts.get("Verde",0),"#16A34A"),
        ("Amarelo",counts.get("Amarelo",0),"#F59E0B"),
        ("Vermelho",counts.get("Vermelho",0),"#DC2626"),
    ]
    chips=''.join(
        f'<div class="perf-chip" style="--chip:{color}"><span>{label}</span><strong>{value}</strong></div>'
        for label,value,color in items
    )
    return f'<div class="perf-summary">{chips}</div>'

def channel_summary_html(channels,total):
    items=(("VENDEDORES FRANQUIA",channels.get("VENDEDORES FRANQUIA",0),"blue"),("CANAL NACIONAL",channels.get("CANAL NACIONAL",0),"green"))
    cards=[]
    for name,value,tone in items:
        share=value/total if total else 0
        cards.append(f'<div class="pc-channel-card {tone}"><div class="pc-channel-content"><span>{name}</span><strong>{value}</strong><small>{pct(share)} do total</small><div class="pc-channel-track"><i style="width:{min(100,max(0,share*100)):.1f}%"></i></div></div></div>')
    return '<div class="pc-channel-row">'+''.join(cards)+'</div>'

def team_performance_metrics(summary,team_name,goal):
    local=[]
    for item in summary:
        category=normalize_text(item.get("categoria",""))
        if item.get("equipe")==team_name and item.get("pertence_franquia",True) and category not in {"website","adm","freelance","canal nacional"}:
            local.append(item)
    sales=sum(int(x.get("vendas",0) or 0) for x in local)
    projection=sum(int(x.get("projecao",0) or 0) for x in local)
    elapsed=max((int(x.get("dias",0) or 0) for x in local),default=0)
    planned=max((int(x.get("dias_previstos",0) or 0) for x in local),default=0)
    average=sales/elapsed if elapsed else 0
    missing=max(0,int(goal or 0)-sales)
    remaining=max(0,planned-elapsed)
    needed=missing/remaining if remaining else 0
    attainment=sales/int(goal or 0) if int(goal or 0)>0 else 0
    return {"sales":sales,"projection":projection,"elapsed":elapsed,"planned":planned,"average":average,"missing":missing,"remaining":remaining,"needed":needed,"attainment":attainment}

def team_performance_distribution(items,team_name):
    counts={k:0 for k in ("Azul","Verde","Amarelo","Vermelho")}
    for item in items:
        if item.get("equipe")!=team_name:
            continue
        classification=performance(item.get("media",0))[0]
        if classification in counts:
            counts[classification]+=1
    return counts


def team_performance_distribution_html(counts):
    colors=(("Azul","#0891B2"),("Verde","#16A34A"),("Amarelo","#F59E0B"),("Vermelho","#DC2626"))
    parts=''.join(
        f'<span class="pc-team-perf-item"><i style="background:{color}"></i><b>{counts.get(label,0)}</b></span>'
        for label,color in colors
    )
    return f'<div class="pc-team-performance"><small>PERFORMANCE DA EQUIPE</small><div>{parts}</div></div>'


def team_performance_card_html(title,goal,metrics,tone="internal",performance_counts=None):
    width=min(100,max(0,metrics["attainment"]*100))
    perf_html=team_performance_distribution_html(performance_counts or {})
    return f'''<div class="pc-team-card {tone}"><div class="pc-team-head"><div class="pc-team-title"><b>{html.escape(title.upper())}</b></div><div class="pc-team-goal"><span>META</span><b>{int(goal or 0)}</b></div></div><div class="pc-team-main"><div class="pc-team-sales"><strong>{metrics["sales"]}</strong><span>VENDAS</span></div><div class="pc-team-progress"><b>{pct(metrics["attainment"])}</b><span>DA META</span><div class="pc-team-track"><i style="width:{width:.1f}%"></i></div></div></div><div class="pc-team-stats"><div><span>MÉDIA/DIA</span><strong>{metrics["average"]:.1f}</strong></div><div><span>PROJEÇÃO</span><strong>{metrics["projection"]}</strong></div><div><span>FALTAM</span><strong>{metrics["missing"]}</strong></div><div><span>NECESSÁRIO/DIA</span><strong>{metrics["needed"]:.1f}</strong></div></div>{perf_html}</div>'''


def production_channel_dashboard_html(channels,total,summary,cfg,data_until,updated,visible_team=None):
    internal_goal=int(cfg.get("meta_equipe_interna",0) or 0); external_goal=int(cfg.get("meta_equipe_externa",0) or 0)
    internal=team_performance_metrics(summary,"Equipe Interna",internal_goal); external=team_performance_metrics(summary,"Equipe Externa",external_goal)
    visible_team=visible_team or []
    internal_perf=team_performance_distribution(visible_team,"Equipe Interna")
    external_perf=team_performance_distribution(visible_team,"Equipe Externa")
    return f'''<div class="pc-dashboard pc-dashboard-teams-only"><div class="pc-team-grid">{team_performance_card_html("Equipe Interna",internal_goal,internal,"internal",internal_perf)}{team_performance_card_html("Equipe Externa",external_goal,external,"external",external_perf)}</div></div>'''


def weekly_rank_html(team,week_index):
    ranked=[]
    for x in team:
        sales=x["semanas"][week_index] if week_index < len(x.get("semanas",[])) else 0
        award=x["premios"][week_index] if week_index < len(x.get("premios",[])) else 0
        ranked.append((x,sales,award))
    ranked.sort(key=lambda item:(item[1],item[2]),reverse=True)
    cards=[]
    for pos,(x,sales,award) in enumerate(ranked,1):
        cards.append(
            f'<div class="weekly-rank-card"><div class="weekly-rank-pos">{pos}º</div>'
            f'<div class="weekly-rank-name">{html.escape(str(x["vendedor"]))}</div>'
            f'<div class="weekly-rank-sales"><strong>{sales}</strong><span>VENDAS</span></div>'
            f'<div class="weekly-rank-award"><strong>{money(award)}</strong><span>SEMANAL</span></div></div>'
        )
    return '<div class="weekly-rank-list">'+''.join(cards)+'</div>'

def weekly_seller_history_html(x):
    rows=[]
    for i,sales in enumerate(x.get("semanas",[])):
        award=x["premios"][i] if i < len(x.get("premios",[])) else 0
        rows.append(f'<div class="weekly-history-row"><span>SEMANA {i+1}</span><strong>{sales} vendas</strong><b>{money(award)}</b></div>')
    return (f'<div class="weekly-history"><div class="weekly-history-name">{html.escape(str(x["vendedor"]))}</div>'
            +''.join(rows)+f'<div class="weekly-history-total"><span>TOTAL NO MÊS</span><strong>{x.get("vendas",0)} vendas</strong><b>{money(x.get("premio_total",0))}</b></div></div>')

def weekly_desktop_table(team,max_weeks):
    rows=[]
    for x in sorted(team,key=lambda z:(sum(z.get("semanas",[])),z.get("premio_total",0)),reverse=True):
        cells=[f'<td class="weekly-name">{html.escape(str(x["vendedor"]))}</td>']
        for i in range(max_weeks):
            sales=x["semanas"][i] if i < len(x.get("semanas",[])) else 0
            award=x["premios"][i] if i < len(x.get("premios",[])) else 0
            cells.append(f'<td><strong>{sales}</strong><small>vendas</small></td><td><strong>{money(award)}</strong><small>valor</small></td>')
        cells.append(f'<td><strong>{money(x.get("premio_total",0))}</strong></td>')
        rows.append('<tr>'+''.join(cells)+'</tr>')
    heads=['VENDEDOR']
    for i in range(max_weeks):heads.extend([f'S{i+1} VENDAS',f'S{i+1} VALOR'])
    heads.append('SEMANAIS ACUMULADOS')
    return '<div class="weekly-desktop-table"><table><thead><tr>'+''.join(f'<th>{h}</th>' for h in heads)+'</tr></thead><tbody>'+''.join(rows)+'</tbody></table></div>'

def projection_status_visual(projected_ratio, meta_value=None, projection_value=None):
    try:
        if meta_value in (None, 0, "") or projection_value in (None, ""):
            return "🙂", "AGUARDANDO DADOS"
        ratio=float(projected_ratio)
        if ratio != ratio or ratio < 0:  # NaN ou inválido
            return "🙂", "AGUARDANDO DADOS"
    except (TypeError, ValueError, ZeroDivisionError):
        return "🙂", "AGUARDANDO DADOS"

    if ratio < 0.40:return "😭", "MUITO ABAIXO"
    if ratio < 0.60:return "😟", "ATENÇÃO"
    if ratio < 0.80:return "😐", "PRECISA ACELERAR"
    if ratio < 0.90:return "🙂", "BOM RITMO"
    if ratio < 1.00:return "😄", "QUASE LÁ!"
    if ratio < 1.20:return "😎", "META NO CAMINHO!"
    return "🤩", "VOANDO!"


def projection_status_card(emoji,message):
    return (
        '<div class="seller-kpi projection-status">'
        f'<div class="projection-status-emoji">{emoji}</div>'
        f'<div class="projection-status-message">{html.escape(str(message))}</div>'
        '</div>'
    )

def seller_kpi_card(label,value,sub,cls):
    return f'<div class="seller-kpi {cls}"><small>{html.escape(str(label))}</small><strong>{html.escape(str(value))}</strong><span>{html.escape(str(sub))}</span></div>'

def seller_kpis_html(x):
    meta_value=40  # Meta comercial fixa para o percentual da projeção
    vendas=int(x.get("vendas",0) or 0)
    projecao=int(x.get("projecao",0) or 0)
    meta_pct=projecao/meta_value if meta_value else 0
    classification,color,_=performance(x["media"])
    performance_key=normalize_text(classification)
    status_emoji={"vermelho":"😟","amarelo":"😐","verde":"🙂","azul":"😎"}.get(performance_key,"😟")

    metrics=[
        ("VENDAS",str(vendas),"main"),
        ("PROJEÇÃO",str(projecao),"main"),
        ("MÉDIA/DIA",f'{x["media"]:.2f}',""),
        ("ZEROS",str(x["zeros"]),""),
        ("% META",pct(meta_pct),"main"),
        ("NEO",str(x["neo"]),"neo"),
        ("% NEO",pct(x["neo_pct"]),"neo"),
    ]
    metric_html=''.join(
        f'<div class="seller-rank-metric {tone}"><strong>{value}</strong><small>{label}</small></div>'
        for label,value,tone in metrics
    )
    awards=[
        ("PREMIAÇÃO ATUAL",money(x["base"]),"main"),
        ("PREMIAÇÃO PROJ.",money(x["comissao_proj"]),""),
        ("FALTAM PARA 14 NEO",str(max(0,14-int(x.get("neo",0) or 0))),""),
        ("BÔNUS (SE) 100% ADIM",money(x["bonus_adim_proj"]),""),
        ("SEMANAIS",money(x["premio_total"]),""),
        ("TOTAL VAR. PROJ.",money(x["total_variavel_proj"]),"total"),
    ]
    award_html=''.join(
        f'<div class="seller-rank-award {tone}"><strong>{value}</strong><small>{label}</small></div>'
        for label,value,tone in awards
    )
    return (
        f'<div class="seller-ranking-popup" style="--seller-performance:{color}">'
        '<div class="seller-ranking-strip">'
        f'<div class="seller-ranking-metrics">{metric_html}</div>'
        f'<div class="seller-ranking-emoji" aria-label="Performance {html.escape(str(classification))}">{status_emoji}</div>'
        '</div>'
        f'<div class="seller-ranking-awards">{award_html}</div>'
        '</div>'
    )


def ranking_html(ranking,auth_token=""):

    medals=("🥇","🥈","🥉")
    rows=[]
    for i,x in enumerate(ranking):
        classification,color,_=performance(x["media"])
        medal=medals[i] if i<3 else f"{i+1}º"
        meta_pct=x["projecao"]/40
        performance_key=normalize_text(classification)
        status_emoji={
            "vermelho":"😟",
            "amarelo":"😐",
            "verde":"🙂",
            "azul":"😎",
        }.get(performance_key,"😟")
        status_message=""
        rows.append(
            f'<div class="rank-row"><div class="rank-pos">{medal}</div>'
            f'<a class="rank-click" href="?{("auth="+html.escape(str(auth_token),quote=True)+"&") if auth_token else ""}seller={html.escape(str(x["vendedor"]),quote=True)}" target="_self">'
            f'<div class="rank-name" style="background:{color}">' 
            f'<div class="rank-seller"><div class="rank-mobile-head"><div><b>{html.escape(x["vendedor"])}</b><small>{html.escape(x.get("equipe","Equipe Interna"))}</small></div><div class="rank-mobile-status"><strong>{status_emoji}</strong><small>{html.escape(status_message)}</small></div></div></div>' 
            f'<div class="rank-inside">'
            f'<span class="main-kpi"><strong>{x["vendas"]}</strong><small>VENDAS</small></span>'
            f'<span class="main-kpi"><strong>{x["projecao"]}</strong><small>PROJEÇÃO</small></span>'
            f'<span><strong>{x["media"]:.2f}</strong><small>MÉDIA/DIA</small></span>'
            f'<span><strong>{x["zeros"]}</strong><small>ZEROS</small></span>'
            f'<span><strong>{pct(meta_pct)}</strong><small>% META</small></span>'
            f'<span class="neo-highlight"><strong>{x["neo"]}</strong><small>NEO</small></span>'
            f'<span class="neo-highlight"><strong>{pct(x["neo_pct"])}</strong><small>% NEO</small></span>'
            f'<span><strong>{money(x["base"])}</strong><small>PREMIAÇÃO ATUAL</small></span>'
            f'<span><strong>{money(x["comissao_proj"])}</strong><small>PREMIAÇÃO PROJ.</small></span>'
            f'<span><strong>{max(0,14-int(x.get("neo",0) or 0))}</strong><small>FALTAM PARA 14 NEO</small></span>'
            f'<span><strong>{money(x["bonus_adim_proj"])}</strong><small>BÔNUS (SE) 100% ADIM</small></span>'
            f'<span><strong>{money(x["premio_total"])}</strong><small>SEMANAIS</small></span>'
            f'<span class="total-highlight"><strong>{money(x["total_variavel_proj"])}</strong><small>TOTAL VAR. PROJ.</small></span>'
            f'<span class="rank-projection-status desktop-status"><strong class="rank-status-emoji">{status_emoji}</strong><small>{html.escape(status_message)}</small></span>'
            f'</div></div></a></div>'
        )
    return '<div class="rank-card">'+''.join(rows)+'</div>' if rows else '<div class="empty-bi">Nenhum vendedor local ativo para exibir no ranking.</div>'

def daily_series(rows,cfg,data_until):
    relevant=[x for x in rows if x["data_venda"].year==cfg["ano"] and x["data_venda"].month==cfg["mes"] and x["data_venda"]<=data_until]
    by_day={}
    for row in relevant:by_day[row["data_venda"].day]=by_day.get(row["data_venda"].day,0)+1
    last=max(1,data_until.day); cumulative=[]; ideal=[]; running=0
    for day in range(1,last+1):
        running+=by_day.get(day,0); cumulative.append(running); ideal.append(round(cfg["meta_empresa"]*day/31))
    return cumulative,ideal

CSS="""<style>
#MainMenu,footer,header,[data-testid="stDecoration"]{display:none!important}
:root{--navy:#0F172A;--ink:#111827;--muted:#64748B;--line:#E2E8F0;--surface:#FFFFFF;--bg:#F4F7FB;--cyan:#0EA5E9;--green:#22C55E;--amber:#F59E0B;--red:#EF4444}
.stApp{background:var(--bg);color:var(--ink)}.block-container{padding:1rem 1.5rem 2.5rem;max-width:1920px}[data-testid="stSidebar"]{display:none!important}
.bi-topbar{background:linear-gradient(110deg,#0F172A,#172554);color:white;border-radius:14px;padding:18px 22px;margin:0 0 10px;box-shadow:0 8px 30px rgba(15,23,42,.12)}.bi-topbar h1{font-size:1.42rem;margin:0;font-weight:800;letter-spacing:-.02em}.bi-topbar p{margin:4px 0 0;color:#CBD5E1;font-size:.78rem}
.section{font-size:.83rem;font-weight:800;color:#334155;padding:5px 0;margin:14px 0 7px;letter-spacing:.035em;text-transform:uppercase}.metric{position:relative;background:var(--surface);border:1px solid var(--line);border-radius:12px;padding:13px 14px;min-height:92px;margin:2px 0 5px;box-shadow:0 2px 10px rgba(15,23,42,.045);overflow:hidden}.metric:before{content:"";position:absolute;left:0;top:0;bottom:0;width:4px;background:var(--cyan)}.metric span{display:block;font-size:.66rem;font-weight:800;color:#64748B;letter-spacing:.05em;text-transform:uppercase}.metric strong{display:block;font-size:1.65rem;line-height:1.15;color:#0F172A;margin-top:8px;font-weight:800}.metric small{display:block;font-size:.68rem;color:#94A3B8;margin-top:5px}.metric.green:before{background:var(--green)}.metric.yellow:before{background:var(--amber)}.metric.red:before{background:var(--red)}
.bi-panel{background:white;border:1px solid var(--line);border-radius:14px;padding:14px 16px;box-shadow:0 2px 10px rgba(15,23,42,.04)}.rank-card{background:white;border:1px solid var(--line);border-radius:14px;overflow:hidden;box-shadow:0 2px 10px rgba(15,23,42,.04)}.rank-row{display:grid;grid-template-columns:54px 1fr;align-items:center;gap:10px;padding:9px 13px;border-bottom:1px solid #EEF2F7}.rank-row:last-child{border-bottom:0}.rank-pos{font-weight:900;text-align:center}.rank-name{display:grid;grid-template-columns:minmax(220px,.9fr) 3.6fr;align-items:start;gap:14px;min-width:0;padding:12px;border-radius:10px;color:white;box-shadow:0 2px 7px rgba(15,23,42,.10)}.rank-seller{display:flex;flex-direction:column;min-width:0;padding-top:4px}.rank-seller b{white-space:nowrap;overflow:hidden;text-overflow:ellipsis;font-size:.94rem}.rank-seller small{font-size:.65rem;color:rgba(255,255,255,.82)}.rank-inside{display:grid;grid-template-columns:repeat(7,minmax(92px,1fr));gap:7px;align-items:stretch}.rank-inside span{display:flex;flex-direction:column;justify-content:center;align-items:center;min-height:54px;padding:5px 7px;border-left:1px solid rgba(255,255,255,.25);text-align:center}.rank-inside strong{font-size:.92rem;line-height:1.08;font-weight:900;white-space:nowrap}.rank-inside small{font-size:.54rem;color:rgba(255,255,255,.84);margin-top:5px}.rank-inside .main-kpi strong{font-size:1.35rem}.rank-inside .neo-highlight{background:rgba(255,255,255,.14);border-radius:8px}.rank-inside .neo-highlight strong{font-size:1.5rem;text-shadow:0 1px 2px rgba(0,0,0,.18)}.rank-inside .total-highlight{background:rgba(15,23,42,.22);border-radius:8px}.rank-inside .total-highlight strong{font-size:1.05rem}
.table-wrap{overflow:auto;max-height:590px;border:1px solid var(--line);border-radius:12px;background:white}.report{border-collapse:separate;border-spacing:0;white-space:nowrap;width:100%;font-size:.72rem}.report th{position:sticky;top:0;background:#0F172A;color:white;padding:8px 9px;z-index:2;font-size:.65rem}.report td{border-right:1px solid #EEF2F7;border-bottom:1px solid #EEF2F7;padding:6px 8px;text-align:center}.report tr:hover td{background-color:#F8FAFC}.empty-bi{background:white;border:1px dashed #CBD5E1;border-radius:12px;padding:22px;text-align:center;color:#64748B}
.stButton button,.stDownloadButton button{border-radius:9px;background:#0F172A;color:white;border:0;font-weight:750;min-height:40px}.stButton button:hover,.stDownloadButton button:hover{background:#1E293B;color:white;border:0}[data-testid="stPopover"] button{border-radius:10px!important;background:#0F172A!important;color:white!important;border:1px solid #334155!important;min-width:48px!important;font-size:1.35rem!important}[data-testid="stDataFrame"]{border:1px solid var(--line);border-radius:12px;overflow:hidden}.element-container{margin-bottom:.2rem}
@media(max-width:1250px){.block-container{padding:.7rem}.rank-row{grid-template-columns:45px 1fr}.rank-name{grid-template-columns:1fr}.rank-inside{grid-template-columns:repeat(4,1fr)}.metric strong{font-size:1.35rem}}@media(max-width:720px){.bi-topbar{padding:14px}.bi-topbar h1{font-size:1.05rem}.rank-row{grid-template-columns:38px 1fr;padding:7px 4px}.rank-inside{grid-template-columns:repeat(2,1fr)}.block-container{padding:.5rem}}

.exec-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;margin:8px 0 14px}.exec-card{background:white;border:1px solid var(--line);border-radius:14px;padding:14px 16px;box-shadow:0 2px 10px rgba(15,23,42,.05);min-width:0}.exec-card small{display:block;font-size:.64rem;font-weight:900;letter-spacing:.055em;color:#64748B}.exec-card strong{display:block;font-size:1.8rem;line-height:1.05;margin-top:7px;color:#0F172A;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.exec-card span{display:block;font-size:.67rem;color:#94A3B8;margin-top:5px}.exec-card.hero{grid-column:span 2;background:linear-gradient(120deg,#0F172A,#172554);border-color:#172554}.exec-card.hero small,.exec-card.hero strong,.exec-card.hero span{color:white}.exec-card.hero strong{font-size:2.35rem}.exec-card.projection{border-top:4px solid #F59E0B}.exec-card.attainment{border-top:4px solid #22C55E}.exec-card.critical{border-top:4px solid #EF4444}.seller-groups{margin-top:12px}.seller-group-title{font-size:.72rem;font-weight:900;letter-spacing:.08em;color:#475569;margin:14px 0 7px}.seller-group-title.award{margin-top:18px}.seller-kpi-grid{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:9px}.seller-kpi{background:white;border:1px solid var(--line);border-radius:12px;padding:12px;min-width:0}.seller-kpi small{display:block;font-size:.59rem;font-weight:900;color:#64748B;letter-spacing:.035em}.seller-kpi strong{display:block;font-size:1.2rem;color:#0F172A;margin-top:7px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.seller-kpi span{display:block;font-size:.63rem;color:#94A3B8;margin-top:4px}.seller-kpi.primary{background:#0F172A;border-color:#0F172A}.seller-kpi.primary small,.seller-kpi.primary strong,.seller-kpi.primary span{color:white}.seller-kpi.primary strong{font-size:1.55rem}.seller-kpi.total{background:linear-gradient(120deg,#0F172A,#172554)}
@media(max-width:900px){.exec-grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:8px}.exec-card.hero{grid-column:span 2}.exec-card.hero strong{font-size:2rem}.seller-kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr))}.rank-inside{grid-template-columns:repeat(2,minmax(0,1fr))}.rank-name{grid-template-columns:1fr}.rank-inside strong{white-space:normal;overflow-wrap:anywhere}.report{font-size:.68rem}}
@media(max-width:560px){.block-container{padding:.45rem!important}.bi-topbar{border-radius:10px;padding:12px}.exec-grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:7px}.exec-card{padding:11px 10px;border-radius:11px}.exec-card.hero{grid-column:span 2}.exec-card strong{font-size:1.35rem}.exec-card.hero strong{font-size:1.9rem}.exec-card small{font-size:.56rem}.exec-card span{font-size:.58rem}.seller-kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr));gap:7px}.seller-kpi{padding:10px 9px}.seller-kpi strong{font-size:1.05rem}.seller-kpi.primary strong{font-size:1.3rem}.rank-row{grid-template-columns:34px minmax(0,1fr)!important;padding:6px 2px!important}.rank-pos{font-size:.8rem}.rank-name{padding:9px!important;gap:8px!important}.rank-inside{grid-template-columns:repeat(2,minmax(0,1fr))!important}.rank-inside span{min-width:0}.rank-inside strong{font-size:.86rem!important;white-space:normal!important;overflow-wrap:anywhere}.rank-inside .neo-highlight strong{font-size:1.05rem!important}.rank-seller b{white-space:normal!important}.metric strong{white-space:normal;overflow-wrap:anywhere}.stDownloadButton button{width:100%}}

.seller-mobile-primary{display:none}
@media(max-width:560px){.seller-mobile-primary{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;margin-top:12px}.seller-kpi-grid .mobile-duplicate{display:none}.seller-mobile-primary .seller-kpi{min-width:0}.seller-mobile-primary .seller-kpi strong{white-space:normal;overflow-wrap:anywhere}.seller-groups{margin-top:8px}}


.perf-summary{background:white;border:1px solid var(--line);border-radius:14px;padding:12px;display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:10px;box-shadow:0 2px 10px rgba(15,23,42,.04)}.perf-chip{position:relative;border:1px solid #E2E8F0;border-radius:11px;padding:12px 14px;background:#F8FAFC;overflow:hidden}.perf-chip:before{content:"";position:absolute;left:0;top:0;bottom:0;width:5px;background:var(--chip)}.perf-chip span{display:block;font-size:.64rem;font-weight:900;color:#64748B;text-transform:uppercase;letter-spacing:.05em}.perf-chip strong{display:block;font-size:1.65rem;margin-top:6px;color:#0F172A}.channel-summary{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:12px}.channel-group{background:white;border:1px solid var(--line);border-radius:14px;padding:12px;display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;box-shadow:0 2px 10px rgba(15,23,42,.04)}.channel-mini{border:1px solid #E2E8F0;border-radius:11px;padding:13px 14px;background:#F8FAFC;min-width:0}.channel-mini span{display:block;font-size:.64rem;font-weight:900;color:#64748B;letter-spacing:.04em}.channel-mini strong{display:block;font-size:1.75rem;line-height:1.05;margin-top:7px;color:#0F172A}.channel-mini small{display:block;font-size:.66rem;color:#94A3B8;margin-top:5px}
@media(max-width:720px){.perf-summary{grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;padding:8px}.perf-chip{padding:10px 11px}.perf-chip strong{font-size:1.4rem}.channel-summary{grid-template-columns:1fr;gap:8px}.channel-group{grid-template-columns:repeat(2,minmax(0,1fr));gap:7px;padding:8px}.channel-mini{padding:10px}.channel-mini strong{font-size:1.4rem}.rank-card{border-radius:12px}.rank-row{grid-template-columns:28px minmax(0,1fr)!important;gap:4px!important;padding:5px 3px!important}.rank-pos{font-size:.72rem}.rank-name{padding:9px!important;border-radius:10px!important;gap:7px!important}.rank-seller{padding-top:0!important;margin-bottom:3px}.rank-seller b{font-size:.9rem!important;line-height:1.15}.rank-seller small{font-size:.57rem!important}.rank-inside{display:grid!important;grid-template-columns:repeat(6,minmax(0,1fr))!important;gap:5px!important}.rank-inside span{grid-column:span 2;min-height:42px!important;padding:5px 3px!important;border-left:0!important;border:1px solid rgba(255,255,255,.18);border-radius:7px;background:rgba(255,255,255,.06)}.rank-inside .main-kpi{grid-column:span 3!important;background:rgba(15,23,42,.20)}.rank-inside .main-kpi strong{font-size:1.55rem!important}.rank-inside .main-kpi small{font-size:.58rem!important;font-weight:800}.rank-inside strong{font-size:.82rem!important;line-height:1.05!important}.rank-inside small{font-size:.49rem!important;margin-top:3px!important}.rank-inside .neo-highlight{grid-column:span 2!important}.rank-inside .total-highlight{grid-column:span 3!important}.rank-inside .total-highlight strong{font-size:.98rem!important}}


.projection-status{display:flex;flex-direction:column;align-items:center;justify-content:center;text-align:center;background:white;border:1px solid var(--line);box-shadow:none;min-height:100%}.projection-status-emoji{font-size:2.25rem;line-height:1;margin:1px 0 8px}.projection-status-message{font-size:.70rem;line-height:1.15;font-weight:900;letter-spacing:.035em;color:#475569;text-align:center;word-break:normal;overflow-wrap:break-word}
@media(max-width:560px){.projection-status{padding:9px 7px!important;min-height:82px}.projection-status-emoji{font-size:1.8rem;margin-bottom:6px}.projection-status-message{font-size:.58rem;line-height:1.12}}


.rank-inside .rank-projection-status{background:rgba(255,255,255,.12);border-radius:8px;border-left:0}.rank-inside .rank-projection-status .rank-status-emoji{font-size:1.7rem;line-height:1}.rank-inside .rank-projection-status small{font-size:.52rem;font-weight:900;line-height:1.05;text-align:center}
@media(max-width:720px){.rank-inside .rank-projection-status{grid-column:span 2!important}.rank-inside .rank-projection-status .rank-status-emoji{font-size:1.45rem!important}.rank-inside .rank-projection-status small{font-size:.46rem!important;line-height:1.05!important}}


.bi-topbar-nav{display:flex;align-items:center;justify-content:space-between;gap:24px}.bi-brand{min-width:0;flex:1}.top-nav{display:flex;align-items:center;justify-content:flex-end;gap:6px;flex-wrap:wrap}.top-nav-item{display:inline-flex;align-items:center;justify-content:center;padding:9px 12px;border-radius:9px;color:#CBD5E1!important;text-decoration:none!important;font-size:.68rem;font-weight:800;letter-spacing:.02em;white-space:nowrap;border:1px solid transparent;transition:.15s ease}.top-nav-item:hover{background:rgba(255,255,255,.09);color:white!important}.top-nav-item.active{background:white;color:#0F172A!important;border-color:rgba(255,255,255,.7);box-shadow:0 2px 8px rgba(0,0,0,.12)}
@media(max-width:980px){.bi-topbar-nav{align-items:flex-start;flex-direction:column;gap:12px}.top-nav{justify-content:flex-start;width:100%}.top-nav-item{padding:8px 10px;font-size:.62rem}}
@media(max-width:560px){.bi-topbar-nav{gap:10px}.top-nav{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:6px}.top-nav-item{width:100%;padding:8px 6px;font-size:.58rem}.top-nav-item:last-child{grid-column:span 2}.bi-brand p{font-size:.68rem!important}}


/* Navegação nativa: troca apenas a área da aplicação, sem abrir nova página/aba. */
[data-testid="stSegmentedControl"]{margin-top:-18px;margin-bottom:10px;background:#172554;border-radius:0 0 14px 14px;padding:0 16px 14px}
[data-testid="stSegmentedControl"] button{color:#CBD5E1!important;border-color:rgba(255,255,255,.16)!important;font-weight:800!important;font-size:.68rem!important}
[data-testid="stSegmentedControl"] button[aria-pressed="true"]{background:#FFFFFF!important;color:#0F172A!important;border-color:#FFFFFF!important}
[data-testid="stSegmentedControl"] button:hover{background:rgba(255,255,255,.10)!important;color:white!important}
@media(max-width:720px){[data-testid="stSegmentedControl"]{padding:0 8px 10px;overflow-x:auto}[data-testid="stSegmentedControl"]>div{min-width:max-content}[data-testid="stSegmentedControl"] button{font-size:.58rem!important;padding-left:8px!important;padding-right:8px!important}}


.rank-click{display:block;color:inherit!important;text-decoration:none!important;min-width:0}.rank-click:hover .rank-name{filter:brightness(1.03);box-shadow:0 4px 12px rgba(15,23,42,.18);transform:translateY(-1px)}.rank-name{transition:filter .12s ease,box-shadow .12s ease,transform .12s ease}.login-shell{min-height:58vh;display:flex;align-items:center;justify-content:center;padding:32px 12px 10px}.login-card{width:min(520px,100%);background:linear-gradient(120deg,#0F172A,#172554);border-radius:18px;padding:28px 26px;color:white;box-shadow:0 14px 44px rgba(15,23,42,.18);margin-bottom:4px}.login-brand{font-weight:900;font-size:1.35rem;letter-spacing:-.02em}.login-title{font-size:1rem;font-weight:800;margin-top:24px}.login-sub{color:#CBD5E1;font-size:.78rem;margin-top:5px}
@media(max-width:560px){.login-shell{min-height:36vh;padding:18px 4px 4px}.login-card{padding:22px 18px;border-radius:14px}.login-brand{font-size:1.05rem}.rank-click{width:100%}[data-testid="stDialog"] [role="dialog"]{max-width:calc(100vw - 14px)!important;width:calc(100vw - 14px)!important;max-height:92vh!important}[data-testid="stDialog"] .seller-kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr))!important}[data-testid="stDialog"] .seller-mobile-primary{display:grid!important}}


.seller-dialog-meta{display:flex;align-items:center;justify-content:space-between;gap:8px;margin:-4px 0 8px;padding:7px 10px;border-radius:9px;background:#F8FAFC;border-left:4px solid var(--seller-color);font-size:.72rem;color:#64748B}.seller-dialog-meta b{color:#334155;font-size:.7rem}
@media(max-width:560px){
[data-testid="stDialog"] [role="dialog"]{width:calc(100vw - 12px)!important;max-width:calc(100vw - 12px)!important;max-height:94dvh!important;margin:3dvh auto!important;overflow:hidden!important}
[data-testid="stDialog"] [role="dialog"]>div{max-height:94dvh!important;overflow-y:auto!important;padding:.65rem .65rem .8rem!important}
[data-testid="stDialog"] h2{font-size:1.1rem!important;line-height:1.1!important;margin:0 0 .3rem!important}
[data-testid="stDialog"] .seller-dialog-meta{margin:-2px 0 6px;padding:5px 8px;font-size:.62rem}.seller-dialog-meta b{font-size:.62rem}
[data-testid="stDialog"] .seller-mobile-primary{display:grid!important;grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:6px!important;margin:0 0 7px!important}
[data-testid="stDialog"] .seller-mobile-primary .seller-kpi{min-height:70px!important;padding:8px!important;border-radius:10px!important}
[data-testid="stDialog"] .seller-mobile-primary .seller-kpi strong{font-size:1.18rem!important;margin-top:4px!important}
[data-testid="stDialog"] .seller-mobile-primary .seller-kpi small{font-size:.53rem!important;line-height:1.05!important}
[data-testid="stDialog"] .seller-mobile-primary .seller-kpi span{font-size:.54rem!important;margin-top:3px!important}
[data-testid="stDialog"] .seller-groups{margin-top:4px!important}
[data-testid="stDialog"] .seller-group-title{font-size:.61rem!important;margin:7px 0 4px!important;letter-spacing:.05em!important}
[data-testid="stDialog"] .seller-group-title.award{margin-top:8px!important}
[data-testid="stDialog"] .seller-kpi-grid{grid-template-columns:repeat(3,minmax(0,1fr))!important;gap:5px!important}
[data-testid="stDialog"] .seller-kpi-grid .seller-kpi{min-height:52px!important;padding:6px 5px!important;border-radius:9px!important}
[data-testid="stDialog"] .seller-kpi-grid .seller-kpi strong{font-size:.86rem!important;margin-top:3px!important;white-space:normal!important;line-height:1.05!important}
[data-testid="stDialog"] .seller-kpi-grid .seller-kpi small{font-size:.47rem!important;line-height:1.05!important;letter-spacing:.015em!important}
[data-testid="stDialog"] .seller-kpi-grid .seller-kpi span{display:none!important}
[data-testid="stDialog"] .mobile-duplicate{display:none!important}
[data-testid="stDialog"] .stButton{display:none!important}
}


.integrated-header{display:flex;align-items:center;justify-content:space-between;gap:18px}.header-account{display:flex;align-items:center;gap:14px;flex:0 0 auto}.header-user{font-size:.74rem;font-weight:800;color:#E2E8F0;white-space:nowrap}.header-actions{display:flex;gap:7px}.header-actions a{display:inline-flex;align-items:center;justify-content:center;min-height:34px;padding:0 11px;border:1px solid rgba(255,255,255,.24);border-radius:8px;color:white!important;text-decoration:none!important;font-size:.65rem;font-weight:900;letter-spacing:.03em}.header-actions a:hover{background:rgba(255,255,255,.10)}
.rank-mobile-status{display:none}.rank-mobile-head{display:contents}
@media(max-width:560px){
.integrated-header{padding:11px 12px!important;gap:8px!important;align-items:flex-start!important}.integrated-header .bi-brand{min-width:0;flex:1}.integrated-header .bi-brand h1{font-size:.95rem!important;white-space:normal}.integrated-header .bi-brand p{display:none}.header-account{flex-direction:column;align-items:flex-end;gap:5px;max-width:44%}.header-user{font-size:.58rem;max-width:100%;overflow:hidden;text-overflow:ellipsis}.header-actions{gap:4px}.header-actions a{min-height:27px;padding:0 7px;font-size:.52rem;border-radius:6px}
.rank-card{overflow:visible!important}.rank-row{grid-template-columns:30px minmax(0,1fr)!important;gap:5px!important;padding:5px 2px!important}.rank-pos{font-size:.76rem}.rank-click{min-width:0!important;width:100%!important}.rank-name{display:block!important;padding:9px!important;border-radius:10px!important;min-width:0!important;width:100%!important;box-sizing:border-box!important}.rank-seller{padding:0!important}.rank-mobile-head{display:flex!important;align-items:flex-start!important;justify-content:space-between!important;gap:8px!important;margin-bottom:7px}.rank-mobile-head>div:first-child{min-width:0;flex:1}.rank-seller b{font-size:.79rem!important;line-height:1.05!important;white-space:normal!important;overflow:visible!important;text-overflow:clip!important}.rank-seller small{font-size:.53rem!important;margin-top:3px!important}.rank-mobile-status{display:flex!important;flex-direction:column!important;align-items:center!important;justify-content:center!important;min-width:60px!important;text-align:center!important}.rank-mobile-status strong{font-size:1.35rem!important;line-height:1!important}.rank-mobile-status small{font-size:.43rem!important;line-height:1.05!important;margin-top:3px!important;color:rgba(255,255,255,.92)!important;font-weight:800!important}.rank-inside{display:grid!important;grid-template-columns:repeat(3,minmax(0,1fr))!important;gap:4px!important}.rank-inside span{min-width:0!important;min-height:42px!important;padding:4px 3px!important;border-left:0!important;background:rgba(255,255,255,.07);border-radius:7px}.rank-inside strong{font-size:.72rem!important;white-space:normal!important;overflow-wrap:anywhere!important}.rank-inside small{font-size:.42rem!important;line-height:1.05!important;margin-top:3px!important}.rank-inside .main-kpi{grid-column:span 1;background:rgba(15,23,42,.18)!important;min-height:52px!important}.rank-inside .main-kpi strong{font-size:1.16rem!important}.rank-inside .neo-highlight strong{font-size:.9rem!important}.rank-inside .total-highlight{grid-column:span 3!important;min-height:48px!important}.rank-inside .total-highlight strong{font-size:1.02rem!important}.rank-inside .desktop-status{display:none!important}
[data-testid="stDialog"] [role="dialog"]{box-sizing:border-box!important;width:calc(100vw - 16px)!important;max-width:calc(100vw - 16px)!important;margin-left:auto!important;margin-right:auto!important;overflow-x:clip!important}[data-testid="stDialog"] [role="dialog"]>div{box-sizing:border-box!important;width:100%!important;max-width:100%!important;padding:.58rem!important;overflow-x:clip!important}[data-testid="stDialog"] .seller-mobile-primary,[data-testid="stDialog"] .seller-kpi-grid{width:100%!important;max-width:100%!important;box-sizing:border-box!important}[data-testid="stDialog"] .seller-mobile-primary{grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:5px!important}[data-testid="stDialog"] .seller-kpi-grid{grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:5px!important}[data-testid="stDialog"] .seller-kpi{box-sizing:border-box!important;min-width:0!important;width:100%!important;max-width:100%!important;padding:7px!important}[data-testid="stDialog"] .seller-kpi strong{white-space:normal!important;overflow-wrap:anywhere!important;word-break:normal!important}[data-testid="stDialog"] .seller-dialog-meta{box-sizing:border-box!important;width:100%!important;max-width:100%!important}
}
@media(max-width:350px){[data-testid="stDialog"] .seller-kpi-grid{grid-template-columns:1fr 1fr!important}.rank-inside{grid-template-columns:repeat(2,minmax(0,1fr))!important}.rank-inside .total-highlight{grid-column:span 2!important}}


.rank-mobile-head>div:first-child{display:flex;flex-direction:column;min-width:0}


/* Ajustes finais exclusivamente mobile: ordem lógica do ranking e dialog sem overflow. */
@media(max-width:560px){
/* Ranking: 6 colunas virtuais para preservar a sequência Vendas/Projeção -> Ritmo -> Neo -> Premiação -> Total. */
.rank-inside{grid-template-columns:repeat(6,minmax(0,1fr))!important;gap:4px!important}
.rank-inside>span:nth-child(1),.rank-inside>span:nth-child(2){grid-column:span 3!important;min-height:51px!important;background:rgba(15,23,42,.18)!important}
.rank-inside>span:nth-child(1) strong,.rank-inside>span:nth-child(2) strong{font-size:1.16rem!important}
.rank-inside>span:nth-child(3),.rank-inside>span:nth-child(4),.rank-inside>span:nth-child(5){grid-column:span 2!important}
.rank-inside>span:nth-child(6),.rank-inside>span:nth-child(7){grid-column:span 3!important;background:rgba(255,255,255,.13)!important}
.rank-inside>span:nth-child(8),.rank-inside>span:nth-child(9),.rank-inside>span:nth-child(10),.rank-inside>span:nth-child(11){grid-column:span 3!important}
.rank-inside>span:nth-child(12){grid-column:span 6!important}
.rank-inside>span:nth-child(13){grid-column:span 6!important;min-height:48px!important;background:rgba(15,23,42,.24)!important}
.rank-inside>span:nth-child(14){grid-column:span 6!important;min-height:48px!important;background:rgba(255,255,255,.13)!important}
.rank-inside>span:nth-child(15){display:none!important}
.rank-inside>span{box-sizing:border-box!important;min-width:0!important;max-width:100%!important}
.rank-inside strong{max-width:100%!important;overflow-wrap:anywhere!important}

/* Dialog do vendedor: o conteúdo é dimensionado para caber de verdade na viewport. */
[data-testid="stDialog"] [role="dialog"]{box-sizing:border-box!important;width:calc(100vw - 16px)!important;max-width:calc(100vw - 16px)!important;min-width:0!important;max-height:94dvh!important;margin:3dvh auto!important}
[data-testid="stDialog"] [role="dialog"]>div{box-sizing:border-box!important;width:100%!important;max-width:100%!important;min-width:0!important;max-height:94dvh!important;overflow-y:auto!important;padding:.58rem!important}
[data-testid="stDialog"] [role="dialog"] *,[data-testid="stDialog"] .seller-mobile-primary,[data-testid="stDialog"] .seller-kpi-grid,[data-testid="stDialog"] .seller-kpi,[data-testid="stDialog"] .seller-dialog-meta{box-sizing:border-box!important;min-width:0!important;max-width:100%!important}
[data-testid="stDialog"] .seller-mobile-primary,[data-testid="stDialog"] .seller-kpi-grid{width:100%!important;grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:5px!important}
[data-testid="stDialog"] .seller-mobile-primary{margin:0 0 6px!important}
[data-testid="stDialog"] .seller-kpi{width:100%!important;padding:7px 6px!important;border-radius:9px!important}
[data-testid="stDialog"] .seller-kpi strong{font-size:clamp(.76rem,3.25vw,.91rem)!important;line-height:1.06!important;white-space:normal!important;overflow-wrap:anywhere!important;word-break:normal!important}
[data-testid="stDialog"] .seller-mobile-primary .seller-kpi strong{font-size:clamp(.98rem,4.4vw,1.18rem)!important}
[data-testid="stDialog"] .seller-kpi small{font-size:.46rem!important;line-height:1.05!important}
[data-testid="stDialog"] .seller-dialog-meta{width:100%!important;margin:-2px 0 5px!important;padding:5px 7px!important}
[data-testid="stDialog"] .seller-group-title{margin:6px 0 4px!important}
}
@media(max-width:340px){
[data-testid="stDialog"] [role="dialog"]{width:calc(100vw - 12px)!important;max-width:calc(100vw - 12px)!important}
[data-testid="stDialog"] .seller-kpi-grid,[data-testid="stDialog"] .seller-mobile-primary{gap:4px!important}
[data-testid="stDialog"] .seller-kpi{padding:6px 5px!important}
.rank-inside strong{font-size:.68rem!important}.rank-inside small{font-size:.38rem!important}
}


/* AJUSTE FINAL — EXCLUSIVAMENTE RANKING MOBILE. Desktop permanece intocado. */
@media(max-width:560px){
  /* reduz altura pelo layout, não pela perda de legibilidade */
  .rank-card{border-radius:11px!important}
  .rank-row{grid-template-columns:25px minmax(0,1fr)!important;gap:3px!important;padding:3px 1px!important}
  .rank-pos{font-size:.76rem!important;line-height:1!important}
  .rank-name{display:block!important;width:100%!important;min-width:0!important;box-sizing:border-box!important;padding:6px 7px!important;border-radius:9px!important;gap:0!important}
  .rank-seller{padding:0!important}
  .rank-mobile-head{display:flex!important;align-items:center!important;justify-content:space-between!important;gap:5px!important;margin:0 0 4px!important;min-height:24px!important}
  .rank-mobile-head>div:first-child{min-width:0!important;flex:1!important}
  .rank-seller b{font-size:.82rem!important;line-height:1.02!important;font-weight:900!important;white-space:nowrap!important;overflow:hidden!important;text-overflow:ellipsis!important}
  .rank-seller small{font-size:.52rem!important;line-height:1!important;margin-top:2px!important}
  .rank-mobile-status{display:flex!important;flex-direction:row!important;align-items:center!important;justify-content:flex-end!important;gap:3px!important;min-width:0!important;max-width:34%!important;text-align:right!important}
  .rank-mobile-status strong{font-size:1.02rem!important;line-height:1!important}
  .rank-mobile-status small{font-size:.42rem!important;line-height:1!important;margin:0!important;font-weight:850!important;white-space:nowrap!important;overflow:hidden!important;text-overflow:ellipsis!important;color:rgba(255,255,255,.94)!important}

  /* 12 colunas permitem concentrar todas as informações em 3 linhas compactas. */
  .rank-inside{display:grid!important;grid-template-columns:repeat(12,minmax(0,1fr))!important;gap:2px!important;align-items:stretch!important}
  .rank-inside span{min-width:0!important;min-height:25px!important;padding:2px 2px!important;border-left:0!important;border-radius:5px!important;background:rgba(255,255,255,.065)!important;box-sizing:border-box!important;text-align:center!important}
  .rank-inside strong{font-size:.66rem!important;line-height:1!important;font-weight:850!important;white-space:nowrap!important;overflow:hidden!important;text-overflow:ellipsis!important;max-width:100%!important}
  .rank-inside small{font-size:.34rem!important;line-height:1!important;margin-top:2px!important;letter-spacing:0!important;white-space:nowrap!important;overflow:hidden!important;text-overflow:ellipsis!important}

  /* LINHA 1 — prioridade máxima: Vendas, Projeção, Premiação atual e projetada. */
  .rank-inside span:nth-child(1),
  .rank-inside span:nth-child(2),
  .rank-inside span:nth-child(8),
  .rank-inside span:nth-child(9){grid-column:span 3!important;grid-row:1!important;min-height:34px!important;background:rgba(15,23,42,.20)!important}
  .rank-inside span:nth-child(1) strong,
  .rank-inside span:nth-child(2) strong{font-size:1.04rem!important;font-weight:950!important}
  .rank-inside span:nth-child(8) strong,
  .rank-inside span:nth-child(9) strong{font-size:.78rem!important;font-weight:950!important}
  .rank-inside span:nth-child(1) small,
  .rank-inside span:nth-child(2) small,
  .rank-inside span:nth-child(8) small,
  .rank-inside span:nth-child(9) small{font-size:.36rem!important;font-weight:850!important}

  /* LINHA 2 — ritmo, meta, Neo e total variável. */
  .rank-inside span:nth-child(13){grid-column:span 4!important;grid-row:2!important;min-height:29px!important;background:rgba(15,23,42,.25)!important}
  .rank-inside span:nth-child(13) strong{font-size:.78rem!important;font-weight:950!important}
  .rank-inside span:nth-child(3),
  .rank-inside span:nth-child(5),
  .rank-inside span:nth-child(6),
  .rank-inside span:nth-child(7){grid-column:span 2!important;grid-row:2!important;min-height:29px!important}
  .rank-inside span:nth-child(6),.rank-inside span:nth-child(7){background:rgba(255,255,255,.13)!important}
  .rank-inside span:nth-child(6) strong,.rank-inside span:nth-child(7) strong{font-size:.72rem!important}

  /* LINHA 3 — complementares financeiros e zeros, sem esconder nenhum dado. */
  .rank-inside span:nth-child(4){grid-column:span 2!important;grid-row:3!important;min-height:26px!important}
  .rank-inside span:nth-child(10){grid-column:span 3!important;grid-row:3!important;min-height:26px!important}
  .rank-inside span:nth-child(11){grid-column:span 4!important;grid-row:3!important;min-height:26px!important}
  .rank-inside span:nth-child(12){grid-column:span 3!important;grid-row:3!important;min-height:26px!important}

  /* Status separado do desktop não ocupa espaço no mobile; emoji/status já estão no cabeçalho. */
  .rank-inside .desktop-status{display:none!important}
}

@media(max-width:350px){
  .rank-row{grid-template-columns:23px minmax(0,1fr)!important}
  .rank-name{padding:5px 6px!important}
  .rank-seller b{font-size:.76rem!important}
  .rank-inside strong{font-size:.61rem!important}
  .rank-inside span:nth-child(1) strong,.rank-inside span:nth-child(2) strong{font-size:.96rem!important}
  .rank-inside span:nth-child(8) strong,.rank-inside span:nth-child(9) strong,.rank-inside span:nth-child(13) strong{font-size:.70rem!important}
}


.pc-dashboard{background:#fff;border:1px solid var(--line);border-radius:14px;padding:14px 16px;box-shadow:0 2px 10px rgba(15,23,42,.04);font-family:inherit}.pc-channel-row{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px;margin-bottom:12px}.pc-channel-card{background:#F8FAFC;border:1px solid var(--line);border-radius:11px;padding:12px 14px;min-width:0}.pc-channel-content{min-width:0}.pc-channel-content span,.pc-team-title,.pc-team-stats span,.pc-team-sales span,.pc-team-progress span,.pc-team-goal span{font-family:inherit;font-size:.68rem;font-weight:850;letter-spacing:.035em;color:#64748B}.pc-channel-content strong{display:block;font-family:inherit;font-size:1.75rem;line-height:1;color:#0F172A;margin:7px 0 4px;font-weight:950}.pc-channel-content small{font-family:inherit;font-size:.66rem;color:#94A3B8}.pc-channel-track{height:5px;background:#E5E7EB;border-radius:99px;margin-top:8px;overflow:hidden}.pc-channel-track i{display:block;height:100%;border-radius:99px;background:#4F6FE8}.pc-channel-card.green .pc-channel-track i{background:#2E9D55}.pc-team-grid{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:10px}.pc-team-card{border:1px solid var(--line);border-top:4px solid #6D4BC3;border-radius:12px;padding:13px 14px;background:#fff;min-width:0;box-shadow:0 2px 10px rgba(15,23,42,.035)}.pc-team-card.external{border-top-color:#24974B}.pc-team-head{display:flex;align-items:center;justify-content:space-between;gap:12px}.pc-team-title{display:flex;align-items:center;color:#475569}.pc-team-title b{font-size:.74rem;font-weight:900}.pc-team-goal{display:flex;align-items:center;gap:8px;background:#F1F5F9;border:1px solid #CBD5E1;border-radius:10px;padding:7px 10px;white-space:nowrap}.pc-team-goal span{font-size:.64rem}.pc-team-goal b{font-family:inherit;font-size:1.45rem;line-height:1;color:#0F172A;font-weight:950}.pc-team-main{display:grid;grid-template-columns:1fr .75fr;align-items:center;gap:16px;padding:14px 2px 13px;border-bottom:1px solid #E8EDF4}.pc-team-sales{display:flex;align-items:flex-end;gap:8px}.pc-team-sales strong{font-family:inherit;font-size:2.3rem;line-height:.95;color:#0F172A;font-weight:950}.pc-team-sales span{padding-bottom:4px}.pc-team-progress{text-align:right}.pc-team-progress b{font-family:inherit;font-size:1.05rem;color:#0F172A;font-weight:900}.pc-team-progress span{margin-left:4px;font-size:.62rem}.pc-team-track{height:6px;background:#E8EBF0;border-radius:99px;margin-top:8px;overflow:hidden}.pc-team-track i{display:block;height:100%;background:#6D4BC3;border-radius:99px}.pc-team-card.external .pc-team-track i{background:#24974B}.pc-team-stats{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));padding-top:12px}.pc-team-stats>div{text-align:center;padding:0 7px;border-right:1px solid #E2E8F0;min-width:0}.pc-team-stats>div:last-child{border-right:0}.pc-team-stats span{display:block;white-space:normal;font-size:.60rem}.pc-team-stats strong{display:block;font-family:inherit;font-size:1.15rem;color:#0F172A;margin:6px 0 0;font-weight:900}@media(max-width:700px){.pc-dashboard{padding:10px}.pc-channel-row{grid-template-columns:1fr 1fr;gap:7px;margin-bottom:9px}.pc-channel-card{padding:10px}.pc-channel-content span,.pc-team-title,.pc-team-stats span,.pc-team-sales span,.pc-team-progress span,.pc-team-goal span{font-size:.58rem}.pc-channel-content strong{font-size:1.42rem}.pc-team-grid{grid-template-columns:1fr;gap:8px}.pc-team-card{padding:10px}.pc-team-title b{font-size:.68rem}.pc-team-goal{padding:6px 8px}.pc-team-goal b{font-size:1.28rem}.pc-team-sales strong{font-size:2rem}.pc-team-progress b{font-size:.96rem}.pc-team-stats strong{font-size:1.03rem}}@media(max-width:360px){.pc-team-stats{grid-template-columns:repeat(2,1fr);row-gap:10px}.pc-team-stats>div:nth-child(2){border-right:0}.pc-team-goal b{font-size:1.18rem}}
.weekly-rank-list{display:grid;gap:7px;margin:8px 0 12px}.weekly-rank-card{display:grid;grid-template-columns:42px minmax(160px,1fr) 120px 160px;align-items:center;gap:10px;background:white;border:1px solid var(--line);border-radius:11px;padding:10px 13px;box-shadow:0 2px 8px rgba(15,23,42,.035)}.weekly-rank-pos{font-weight:900;color:#475569;text-align:center}.weekly-rank-name{font-size:.78rem;font-weight:900;color:#0F172A;min-width:0;overflow:hidden;text-overflow:ellipsis;white-space:nowrap}.weekly-rank-sales,.weekly-rank-award{display:flex;flex-direction:column;align-items:flex-end}.weekly-rank-sales strong{font-size:1.25rem;color:#0F172A}.weekly-rank-award strong{font-size:1rem;color:#0F172A}.weekly-rank-sales span,.weekly-rank-award span{font-size:.52rem;font-weight:850;color:#64748B;margin-top:2px}.weekly-history{background:white;border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin:8px 0 14px}.weekly-history-name{font-size:.82rem;font-weight:900;color:#0F172A;margin-bottom:8px}.weekly-history-row,.weekly-history-total{display:grid;grid-template-columns:1fr 1fr 1fr;gap:10px;align-items:center;padding:8px 0;border-top:1px solid #EEF2F7}.weekly-history-row span,.weekly-history-total span{font-size:.6rem;font-weight:850;color:#64748B}.weekly-history-row strong,.weekly-history-total strong{font-size:.76rem;color:#0F172A}.weekly-history-row b,.weekly-history-total b{text-align:right;font-size:.76rem;color:#0F172A}.weekly-history-total{background:#F8FAFC;margin:5px -6px -4px;padding:10px 6px;border-radius:8px}.weekly-desktop-table{overflow:auto;border:1px solid var(--line);border-radius:12px;background:white;margin-top:12px}.weekly-desktop-table table{border-collapse:collapse;width:100%;white-space:nowrap;font-size:.68rem}.weekly-desktop-table th{background:#0F172A;color:white;padding:8px;font-size:.6rem}.weekly-desktop-table td{padding:8px;border-right:1px solid #EEF2F7;border-bottom:1px solid #EEF2F7;text-align:center}.weekly-desktop-table td strong{display:block;font-size:.72rem}.weekly-desktop-table td small{font-size:.5rem;color:#94A3B8}.weekly-desktop-table .weekly-name{text-align:left;font-weight:850;position:sticky;left:0;background:white;z-index:1}
@media(max-width:700px){.weekly-rank-list{gap:5px}.weekly-rank-card{grid-template-columns:28px minmax(0,1fr) 74px 104px;gap:5px;padding:7px 8px;border-radius:9px}.weekly-rank-pos{font-size:.68rem}.weekly-rank-name{font-size:.72rem}.weekly-rank-sales strong{font-size:1.06rem}.weekly-rank-award strong{font-size:.76rem}.weekly-rank-sales span,.weekly-rank-award span{font-size:.43rem}.weekly-history{padding:10px}.weekly-history-row,.weekly-history-total{grid-template-columns:.8fr 1fr 1fr;gap:6px;padding:7px 0}.weekly-history-row span,.weekly-history-total span{font-size:.52rem}.weekly-history-row strong,.weekly-history-total strong,.weekly-history-row b,.weekly-history-total b{font-size:.68rem}.weekly-desktop-table{display:none}}

.weekly-game-list{display:grid;gap:7px;margin:9px 0 12px}.weekly-game-card{background:#fff;border:1px solid var(--line);border-radius:12px;padding:10px 12px;box-shadow:0 2px 8px rgba(15,23,42,.035)}.weekly-game-head{display:grid;grid-template-columns:34px minmax(0,1fr) auto;align-items:center;gap:7px}.weekly-game-head b{font-size:.78rem;color:#334155;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.weekly-pos{font-size:.72rem;font-weight:950;color:#64748B}.weekly-money-emoji{font-size:1rem;white-space:nowrap;letter-spacing:-1px}.weekly-game-main{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:6px}.weekly-game-main>div{display:flex;align-items:baseline;gap:6px;background:#F8FAFC;border-radius:8px;padding:6px 8px}.weekly-game-main strong{font-size:1.28rem;line-height:1;color:#0F172A;font-weight:950}.weekly-game-main small{font-size:.52rem;color:#64748B;font-weight:900}.weekly-prize strong{font-size:1.04rem}.weekly-target{margin-top:6px;padding:5px 8px;border-radius:7px;background:#FFF7ED;color:#9A3412;font-size:.64rem;font-weight:750}.weekly-target.max{background:#ECFDF5;color:#166534}.weekly-management-table{overflow:auto;max-height:470px;border:1px solid var(--line);border-radius:10px;background:#fff}.weekly-management-table table{border-collapse:collapse;width:100%;white-space:nowrap;font-size:.68rem}.weekly-management-table th{position:sticky;top:0;background:#0F172A;color:#fff;padding:7px 8px;font-size:.60rem;z-index:1}.weekly-management-table td{padding:6px 8px;border-bottom:1px solid #EEF2F7;border-right:1px solid #EEF2F7;text-align:center}.weekly-management-table td:first-child{text-align:left;font-weight:800;color:#334155}@media(max-width:560px){.weekly-game-list{gap:5px}.weekly-game-card{padding:7px 8px;border-radius:10px}.weekly-game-head{grid-template-columns:27px minmax(0,1fr) auto;gap:5px}.weekly-game-head b{font-size:.72rem}.weekly-pos{font-size:.64rem}.weekly-money-emoji{font-size:.84rem}.weekly-game-main{gap:5px;margin-top:4px}.weekly-game-main>div{padding:5px 6px}.weekly-game-main strong{font-size:1.12rem}.weekly-prize strong{font-size:.94rem}.weekly-game-main small{font-size:.46rem}.weekly-target{font-size:.57rem;margin-top:4px;padding:4px 6px}}

/* Cabeçalho CDT — alteração restrita ao topo/navegação. */
.st-key-cdt_top_header{background:linear-gradient(112deg,#075B35,#0B7A43);border-radius:13px;padding:11px 14px!important;margin:0 0 5px!important;box-shadow:0 7px 22px rgba(7,91,53,.16)}
.st-key-cdt_top_header [data-testid="stHorizontalBlock"]{align-items:center!important;gap:.45rem!important}
.cdt-brandline{font-size:.60rem;font-weight:900;letter-spacing:.10em;text-transform:uppercase;color:#BDF28B;margin-bottom:2px}
.cdt-title{font-size:1.16rem;font-weight:950;line-height:1.03;letter-spacing:-.015em;color:#fff}
.cdt-unit{font-size:.70rem;font-weight:700;color:#DCEFE4;margin-top:2px}
.cdt-session{display:flex;align-items:center;gap:6px;margin-top:7px;min-width:0;color:#EAF7EF;font-size:.68rem;font-weight:750}
.cdt-session-name{display:block;max-width:100%;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.st-key-cdt_top_header [data-testid="stPopover"]{display:flex;justify-content:flex-end}
.st-key-cdt_top_header [data-testid="stPopover"]>button{width:38px!important;min-width:38px!important;height:34px!important;min-height:34px!important;padding:0!important;border-radius:9px!important;background:rgba(255,255,255,.12)!important;border:1px solid rgba(255,255,255,.22)!important;color:#fff!important;font-size:1.25rem!important;box-shadow:none!important}
.st-key-cdt_top_header [data-testid="stPopover"]>button:hover{background:rgba(255,255,255,.20)!important}
div[data-testid="stPopoverBody"]{border-radius:11px!important}
div[data-testid="stPopoverBody"] .cdt-menu-user{font-size:.70rem;font-weight:850;color:#334155;padding:2px 2px 7px;border-bottom:1px solid #E2E8F0;margin-bottom:5px;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
div[data-testid="stPopoverBody"] .stButton button{background:transparent!important;color:#334155!important;border:0!important;justify-content:flex-start!important;min-height:34px!important;padding:5px 7px!important;font-size:.72rem!important;box-shadow:none!important}
div[data-testid="stPopoverBody"] .stButton button:hover{background:#F1F5F9!important;color:#075B35!important}
.st-key-top_nav_area{margin:-1px 0 0!important}
.st-key-top_nav_area [data-testid="stSegmentedControl"]{background:transparent!important;border:0!important;padding:0!important;min-height:36px!important}
.st-key-top_nav_area [data-testid="stSegmentedControl"]>div{gap:18px!important;border:0!important;background:transparent!important;padding:0 4px!important}
.st-key-top_nav_area [data-testid="stSegmentedControl"] button{background:transparent!important;border:0!important;border-bottom:3px solid transparent!important;border-radius:0!important;color:#64748B!important;min-height:35px!important;padding:6px 5px 5px!important;font-size:.70rem!important;font-weight:850!important;box-shadow:none!important}
.st-key-top_nav_area [data-testid="stSegmentedControl"] button[aria-pressed="true"]{color:#075B35!important;border-bottom-color:#67D443!important;font-weight:950!important}
.cdt-update{font-size:.62rem;color:#64748B;font-weight:650;margin:1px 3px 5px;line-height:1.2}
@media(max-width:560px){
 .block-container{padding-top:.35rem!important}
 .st-key-cdt_top_header{padding:9px 10px!important;border-radius:11px;margin-bottom:3px!important}
 .st-key-cdt_top_header [data-testid="stHorizontalBlock"]{gap:.2rem!important}
 .cdt-brandline{font-size:.50rem;margin-bottom:1px}
 .cdt-title{font-size:.98rem}
 .cdt-unit{font-size:.61rem;margin-top:1px}
 .cdt-session{font-size:.60rem;margin-top:5px;gap:4px}
 .st-key-cdt_top_header [data-testid="stPopover"]>button{width:34px!important;min-width:34px!important;height:31px!important;min-height:31px!important;font-size:1.12rem!important}
 .st-key-top_nav_area [data-testid="stSegmentedControl"]{min-height:32px!important}
 .st-key-top_nav_area [data-testid="stSegmentedControl"]>div{gap:13px!important}
 .st-key-top_nav_area [data-testid="stSegmentedControl"] button{min-height:31px!important;font-size:.64rem!important;padding:4px 4px 4px!important}
 .cdt-update{font-size:.56rem;margin:0 2px 4px}
}
@media(max-width:340px){
 .cdt-title{font-size:.91rem}.cdt-session-name{max-width:205px}.st-key-top_nav_area [data-testid="stSegmentedControl"]>div{gap:8px!important}
}

/* Seletor semanal compacto — UI/UX, sem alteração da lógica de semanas. */
.weekly-current-note{display:none}
@media(max-width:700px){
  .st-key-weekly_week_nav{margin:0 0 2px!important;padding:0!important;overflow:hidden!important}
  .st-key-weekly_week_nav [data-testid="stSegmentedControl"]{width:100%!important;min-height:38px!important;overflow-x:auto!important;overflow-y:hidden!important;scrollbar-width:none!important;background:#F1F5F9!important;border:1px solid #E2E8F0!important;border-radius:11px!important;padding:3px!important;box-sizing:border-box!important}
  .st-key-weekly_week_nav [data-testid="stSegmentedControl"]::-webkit-scrollbar{display:none!important}
  .st-key-weekly_week_nav [data-testid="stSegmentedControl"]>div{display:flex!important;flex-wrap:nowrap!important;width:max-content!important;min-width:100%!important;gap:2px!important;background:transparent!important;border:0!important;padding:0!important}
  .st-key-weekly_week_nav [data-testid="stSegmentedControl"] button{flex:1 0 auto!important;min-width:45px!important;min-height:32px!important;height:32px!important;padding:4px 8px!important;border:0!important;border-radius:8px!important;background:transparent!important;color:#64748B!important;font-size:.68rem!important;font-weight:850!important;white-space:nowrap!important;box-shadow:none!important}
  .st-key-weekly_week_nav [data-testid="stSegmentedControl"] button[aria-pressed="true"]{background:#075B35!important;color:#fff!important;font-weight:950!important;box-shadow:0 2px 6px rgba(7,91,53,.18)!important}
  .st-key-weekly_week_nav [data-testid="stSegmentedControl"] button:not([aria-pressed="true"]):hover{background:#E7EFEA!important;color:#075B35!important}
  .weekly-current-note{display:block!important;text-align:right!important;font-size:.48rem!important;line-height:1!important;color:#0B7A43!important;font-weight:900!important;letter-spacing:.05em!important;margin:2px 4px 0!important;height:9px!important}
  .weekly-rank-title{margin-top:5px!important;margin-bottom:5px!important;padding-top:2px!important}
}
@media(max-width:360px){
  .st-key-weekly_week_nav [data-testid="stSegmentedControl"] button{min-width:42px!important;padding:4px 6px!important;font-size:.64rem!important}
}

/* Conta/sessão agrupada no cabeçalho — UI/UX apenas. */
.st-key-cdt_top_header [data-testid="stHorizontalBlock"]{align-items:center!important}
.st-key-cdt_top_header [data-testid="stPopover"]{display:flex!important;justify-content:flex-end!important;width:100%!important}
.st-key-cdt_top_header [data-testid="stPopover"]>button{width:auto!important;max-width:100%!important;min-width:0!important;height:34px!important;min-height:34px!important;padding:0 10px!important;border-radius:9px!important;background:rgba(255,255,255,.11)!important;border:1px solid rgba(255,255,255,.20)!important;color:#fff!important;font-size:.68rem!important;font-weight:800!important;line-height:1!important;box-shadow:none!important;white-space:nowrap!important;overflow:hidden!important;text-overflow:ellipsis!important;justify-content:flex-end!important}
.st-key-cdt_top_header [data-testid="stPopover"]>button:hover{background:rgba(255,255,255,.18)!important;border-color:rgba(255,255,255,.28)!important}
div[data-testid="stPopoverBody"]{min-width:155px!important;max-width:220px!important;border-radius:10px!important;box-shadow:0 10px 28px rgba(15,23,42,.16)!important;padding:5px!important}
div[data-testid="stPopoverBody"] .stButton{margin:0!important}
div[data-testid="stPopoverBody"] .stButton button{min-height:34px!important;padding:6px 9px!important;border-radius:7px!important;background:transparent!important;color:#334155!important;border:0!important;font-size:.72rem!important;font-weight:800!important;justify-content:flex-start!important;box-shadow:none!important}
div[data-testid="stPopoverBody"] .stButton button:hover{background:#F1F5F9!important;color:#075B35!important}
@media(max-width:700px){
 .st-key-cdt_top_header [data-testid="stHorizontalBlock"]{gap:.35rem!important}
 .st-key-cdt_top_header [data-testid="column"]:first-child{min-width:0!important}
 .st-key-cdt_top_header [data-testid="column"]:last-child{min-width:112px!important;max-width:46%!important}
 .st-key-cdt_top_header [data-testid="stPopover"]>button{height:31px!important;min-height:31px!important;padding:0 8px!important;font-size:.60rem!important;max-width:100%!important}
}
@media(max-width:430px){
 .st-key-cdt_top_header [data-testid="stHorizontalBlock"]{align-items:flex-start!important}
 .st-key-cdt_top_header [data-testid="column"]:last-child{min-width:105px!important;max-width:48%!important}
 .st-key-cdt_top_header [data-testid="stPopover"]>button{font-size:.57rem!important;padding:0 7px!important}
}
@media(max-width:340px){
 .st-key-cdt_top_header [data-testid="column"]:last-child{min-width:96px!important;max-width:47%!important}
 .st-key-cdt_top_header [data-testid="stPopover"]>button{font-size:.54rem!important;padding:0 6px!important}
}

/* Visão Geral compacta — somente layout/agrupamento; cálculos permanecem intactos. */
.exec-compact-grid{display:grid;grid-template-columns:2fr 1fr 1fr;gap:9px;margin:6px 0 10px;align-items:stretch}
.exec-compact-card{background:#fff;border:1px solid var(--line);border-radius:12px;padding:10px 12px;box-shadow:0 2px 9px rgba(15,23,42,.045);min-width:0}
.exec-compact-title{font-size:.58rem;line-height:1;font-weight:900;letter-spacing:.055em;color:#64748B;margin-bottom:8px;text-transform:uppercase}
.exec-performance{background:linear-gradient(120deg,#0F172A,#172554);border-color:#172554;color:#fff}
.exec-performance .exec-compact-title,.exec-performance small,.exec-performance strong{color:#fff}
.exec-performance-values{display:grid;grid-template-columns:1.25fr 1fr 1fr;gap:6px;align-items:end}
.exec-performance-values>div,.exec-pair-values>div{min-width:0}
.exec-performance-values small,.exec-pair-values small{display:block;font-size:.52rem;line-height:1.05;font-weight:850;letter-spacing:.035em;color:#64748B;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.exec-performance-values strong{display:block;font-size:1.42rem;line-height:1.02;margin-top:4px;font-weight:900;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.exec-performance-values .exec-main-value strong{font-size:1.85rem}
.exec-pair-values{display:grid;grid-template-columns:1fr 1fr;gap:7px;align-items:end}
.exec-pair-values strong{display:block;font-size:1.22rem;line-height:1.03;margin-top:4px;color:#0F172A;font-weight:900;white-space:nowrap;overflow:hidden;text-overflow:ellipsis}
.exec-goal{border-top:3px solid #F59E0B}.exec-energy{border-top:3px solid #0EA5E9}
.perf-section-compact{margin-top:10px!important;margin-bottom:5px!important}
.perf-summary{gap:6px!important;margin:0 0 8px!important}
.perf-chip{min-height:46px!important;padding:6px 9px!important;border-radius:9px!important}
.perf-chip span{font-size:.52rem!important}.perf-chip strong{font-size:1.08rem!important}
@media(max-width:760px){
  .exec-compact-grid{grid-template-columns:1fr 1fr;gap:6px;margin:4px 0 7px}
  .exec-performance{grid-column:1/-1;padding:9px 10px}
  .exec-compact-card{padding:8px 9px;border-radius:10px}
  .exec-compact-title{font-size:.51rem;margin-bottom:6px}
  .exec-performance-values{gap:4px}
  .exec-performance-values small,.exec-pair-values small{font-size:.45rem}
  .exec-performance-values strong{font-size:1.14rem;margin-top:3px}
  .exec-performance-values .exec-main-value strong{font-size:1.48rem}
  .exec-pair-values{gap:4px}
  .exec-pair-values strong{font-size:1rem;margin-top:3px}
  .perf-summary{display:grid!important;grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:4px!important}
  .perf-chip{min-height:39px!important;padding:5px 7px!important}
  .perf-chip strong{font-size:.96rem!important}
}
@media(max-width:340px){
  .exec-performance-values small,.exec-pair-values small{font-size:.41rem}
  .exec-performance-values strong{font-size:1.02rem}.exec-performance-values .exec-main-value strong{font-size:1.34rem}
  .exec-pair-values strong{font-size:.91rem}
}

/* Topo conforme referência: compacto, horizontal e sem logo/pin. */
.st-key-cdt_top_header{background:linear-gradient(110deg,#075B35,#0A6B40)!important;border-radius:10px!important;padding:7px 12px!important;margin:0 0 4px!important;box-shadow:0 3px 12px rgba(7,91,53,.12)!important}
.st-key-cdt_top_header [data-testid="stHorizontalBlock"]{align-items:center!important;gap:.4rem!important}
.cdt-brandline{font-size:.48rem!important;line-height:1!important;margin:0 0 2px!important;letter-spacing:.10em!important;color:#CFF3B1!important}
.cdt-title{font-size:.92rem!important;line-height:1!important;margin:0!important;color:#fff!important;font-weight:950!important}
.cdt-unit-emphasis{font-size:1.22rem!important;line-height:1!important;font-weight:950!important;letter-spacing:.03em!important;text-align:right!important;color:#fff!important;white-space:nowrap!important}
.st-key-compact_top_strip{background:#fff!important;border:1px solid #E2E8F0!important;border-radius:9px!important;padding:2px 5px!important;margin:0 0 5px!important;box-shadow:0 1px 5px rgba(15,23,42,.035)!important;overflow:hidden!important}
.st-key-compact_top_strip [data-testid="stHorizontalBlock"]{align-items:center!important;gap:.28rem!important}
.st-key-compact_top_strip [data-testid="column"]{min-width:0!important}
.st-key-compact_top_strip [data-testid="stSegmentedControl"]{min-height:28px!important;background:transparent!important;border:0!important;padding:0!important}
.st-key-compact_top_strip [data-testid="stSegmentedControl"]>div{display:flex!important;flex-wrap:nowrap!important;gap:1px!important;background:transparent!important;border:0!important;padding:0!important;overflow-x:auto!important;scrollbar-width:none!important}
.st-key-compact_top_strip [data-testid="stSegmentedControl"]>div::-webkit-scrollbar{display:none!important}
.st-key-compact_top_strip [data-testid="stSegmentedControl"] button{min-height:26px!important;height:26px!important;padding:2px 6px!important;border-radius:6px!important;border:0!important;background:transparent!important;color:#64748B!important;font-size:.56rem!important;font-weight:850!important;white-space:nowrap!important;box-shadow:none!important}
.st-key-compact_top_strip .st-key-top_nav_area [data-testid="stSegmentedControl"] button[aria-pressed="true"]{color:#075B35!important;background:#EAF5EE!important;border-bottom:0!important}
.st-key-compact_top_strip [data-testid="stSegmentedControl"] button[aria-pressed="true"]{background:#F06F61!important;color:#fff!important;font-weight:950!important}
.compact-top-text,.compact-top-month{font-size:.54rem!important;line-height:1.05!important;color:#64748B!important;font-weight:700!important;white-space:nowrap!important;overflow:hidden!important;text-overflow:ellipsis!important}
.compact-top-month{font-weight:900!important;color:#334155!important;text-align:center!important}
.st-key-compact_top_strip [data-testid="stPopover"]>button{min-height:26px!important;height:26px!important;padding:0 6px!important;border-radius:6px!important;background:#F8FAFC!important;color:#475569!important;border:1px solid #E2E8F0!important;font-size:.53rem!important;font-weight:800!important;box-shadow:none!important}
.weekly-current-note,.st-key-weekly_week_nav{display:none!important}
@media(max-width:760px){
 .st-key-cdt_top_header{padding:6px 8px!important;border-radius:9px!important;margin-bottom:3px!important}
 .cdt-brandline{font-size:.42rem!important}.cdt-title{font-size:.82rem!important}.cdt-unit-emphasis{font-size:1.02rem!important}
 .st-key-compact_top_strip{padding:3px 4px!important;overflow:visible!important}
 .st-key-compact_top_strip [data-testid="stHorizontalBlock"]{display:flex!important;flex-wrap:wrap!important;gap:2px 4px!important}
 .st-key-compact_top_strip [data-testid="column"]:nth-child(1){flex:1 1 42%!important;max-width:48%!important}
 .st-key-compact_top_strip [data-testid="column"]:nth-child(2){flex:1 1 48%!important;max-width:52%!important}
 .st-key-compact_top_strip [data-testid="column"]:nth-child(3){flex:0 0 auto!important;max-width:32%!important}
 .st-key-compact_top_strip [data-testid="column"]:nth-child(4){flex:1 1 62%!important;max-width:68%!important;overflow:hidden!important}
 .st-key-compact_top_strip [data-testid="column"]:nth-child(5){flex:0 0 auto!important;max-width:22%!important}
 .st-key-compact_top_strip [data-testid="stSegmentedControl"] button{font-size:.52rem!important;padding:2px 5px!important}
 .compact-top-text,.compact-top-month{font-size:.49rem!important}
}
@media(max-width:390px){
 .st-key-compact_top_strip [data-testid="column"]:nth-child(1){flex-basis:48%!important}
 .st-key-compact_top_strip [data-testid="column"]:nth-child(2){flex-basis:48%!important}
 .st-key-compact_top_strip [data-testid="column"]:nth-child(3){flex-basis:26%!important}
 .st-key-compact_top_strip [data-testid="column"]:nth-child(4){flex-basis:64%!important}
 .st-key-compact_top_strip [data-testid="column"]:nth-child(5){flex-basis:8%!important}
 .st-key-compact_top_strip [data-testid="stPopover"]>button{font-size:0!important;width:26px!important;min-width:26px!important;padding:0!important}
 .st-key-compact_top_strip [data-testid="stPopover"]>button:after{content:"▾";font-size:.65rem!important}
}


/* REFERÊNCIA VISUAL 22/08/2026 — somente layout/CSS do topo e KPIs. */
.st-key-cdt_top_header{
  background:linear-gradient(135deg,#075B35 0%,#08763F 68%,#0A7E43 100%)!important;
  border:1px solid rgba(5,96,55,.35)!important;
  border-radius:28px!important;
  padding:28px 36px 22px!important;
  margin:4px 0 30px!important;
  box-shadow:0 12px 28px rgba(7,91,53,.16)!important;
  overflow:visible!important;
}
.st-key-cdt_top_header [data-testid="stHorizontalBlock"]{gap:18px!important}
.cdt-brandline{font-size:.88rem!important;line-height:1!important;font-weight:950!important;letter-spacing:.01em!important;color:#7FE044!important;margin:0 0 13px!important;text-transform:uppercase!important}
.cdt-title{font-size:2.18rem!important;line-height:1!important;font-weight:950!important;letter-spacing:-.025em!important;color:#fff!important;margin:0!important}
.cdt-unit-emphasis{font-size:1.42rem!important;line-height:1!important;font-weight:950!important;color:#7FE044!important;text-align:left!important;margin-top:18px!important;letter-spacing:-.015em!important}
.st-key-cdt_top_header [data-testid="stPopover"]{display:flex!important;justify-content:flex-end!important;width:100%!important}
.st-key-cdt_top_header [data-testid="stPopover"]>button{
  width:auto!important;min-width:180px!important;max-width:100%!important;height:54px!important;min-height:54px!important;
  padding:0 18px!important;border-radius:15px!important;background:#0E1730!important;border:1px solid rgba(255,255,255,.08)!important;
  color:#fff!important;font-size:.91rem!important;font-weight:850!important;box-shadow:0 5px 14px rgba(3,12,27,.18)!important;
  white-space:nowrap!important;overflow:hidden!important;text-overflow:ellipsis!important;
}
.st-key-header_control_strip{margin-top:52px!important;padding:0!important;background:transparent!important}
.st-key-header_control_strip [data-testid="stHorizontalBlock"]{align-items:center!important;gap:18px!important}
.st-key-header_control_strip [data-testid="stSegmentedControl"]{background:#fff!important;border:1px solid rgba(255,255,255,.45)!important;border-radius:13px!important;padding:0!important;min-height:52px!important;overflow:hidden!important;box-shadow:0 4px 12px rgba(0,0,0,.06)!important}
.st-key-header_control_strip [data-testid="stSegmentedControl"]>div{gap:0!important;background:transparent!important;border:0!important;padding:0!important;width:100%!important}
.st-key-header_control_strip [data-testid="stSegmentedControl"] button{background:#fff!important;color:#182033!important;border:0!important;border-right:1px solid #D9DEE7!important;border-radius:0!important;min-height:52px!important;padding:0 16px!important;font-size:.83rem!important;font-weight:700!important;box-shadow:none!important;white-space:nowrap!important}
.st-key-header_control_strip [data-testid="stSegmentedControl"] button:last-child{border-right:0!important}
.st-key-header_control_strip .st-key-top_nav_area [data-testid="stSegmentedControl"] button[aria-pressed="true"]{background:#fff!important;color:#EF3E38!important;box-shadow:inset 0 0 0 1.5px #F45A55!important;font-weight:850!important}
.st-key-header_control_strip [data-testid="column"]:nth-child(4) [data-testid="stSegmentedControl"] button[aria-pressed="true"]{background:#FFF1F0!important;color:#EF3E38!important;box-shadow:inset 0 0 0 1.5px #F45A55!important;font-weight:900!important}
.header-meta{display:flex;align-items:center;gap:9px;color:#fff;font-size:.82rem;font-weight:800;line-height:1.1;white-space:nowrap;padding:0 6px}
.header-meta-icon{font-size:1.18rem;line-height:1;color:#fff;font-weight:900}
.header-month{font-weight:900}

/* Três cards executivos na proporção da referência. */
.exec-compact-grid{grid-template-columns:1.42fr 1fr 1fr!important;gap:22px!important;margin:0 2px 22px!important}
.exec-compact-card{border-radius:23px!important;padding:28px 30px!important;min-height:210px!important;box-shadow:0 8px 20px rgba(15,23,42,.07)!important}
.exec-performance{background:linear-gradient(135deg,#0C1835,#173466)!important;border:1px solid #193C79!important}
.exec-goal{border:1px solid #E3E7EE!important;border-top:5px solid #F59E0B!important}
.exec-energy{border:1px solid #E3E7EE!important;border-top:5px solid #149BDE!important}
.exec-compact-title{font-size:.92rem!important;line-height:1!important;margin-bottom:34px!important;color:#65728B!important;font-weight:900!important;letter-spacing:.01em!important}
.exec-performance .exec-compact-title{color:#fff!important}
.exec-performance-values,.exec-pair-values{align-items:end!important;gap:18px!important}
.exec-performance-values small,.exec-pair-values small{font-size:.72rem!important;line-height:1!important;font-weight:850!important;letter-spacing:.01em!important;color:#69758E!important}
.exec-performance-values strong{font-size:1.72rem!important;line-height:1!important;margin-top:17px!important}
.exec-performance-values .exec-main-value strong{font-size:1.72rem!important}
.exec-pair-values strong{font-size:1.70rem!important;line-height:1!important;margin-top:17px!important;color:#111A31!important}

/* Ranking diário: cartão enxuto para leitura e captura no celular. */
.daily-share{background:#fff;border:1px solid #DDE5EE;border-radius:18px;overflow:hidden;box-shadow:0 7px 22px rgba(15,23,42,.07);margin:5px 0 10px}
.daily-share-head{display:flex;align-items:flex-end;justify-content:space-between;gap:18px;padding:20px 22px;background:linear-gradient(120deg,#075B35,#08763F);color:#fff}
.daily-share-kicker{font-size:.60rem;font-weight:900;letter-spacing:.10em;color:#91E665}.daily-share-title{font-size:1.35rem;line-height:1.05;font-weight:950;margin-top:5px}.daily-share-date{font-size:.72rem;font-weight:850;color:#E7F7EE;white-space:nowrap}
.daily-share-totals{display:grid;grid-template-columns:repeat(3,minmax(0,1fr));gap:1px;background:#E7EDF3;border-bottom:1px solid #E2E8F0}
.daily-total{background:#F8FAFC;padding:11px 14px;text-align:center}.daily-total small{display:block;font-size:.51rem;font-weight:900;color:#64748B;letter-spacing:.035em}.daily-total strong{display:block;font-size:1.32rem;line-height:1;color:#0F172A;margin-top:5px}.daily-total.neo strong{color:#0878B9}
.daily-team-totals{display:grid;grid-template-columns:repeat(2,minmax(0,1fr));gap:8px;padding:10px 12px;background:#fff;border-bottom:1px solid #E8EDF3}.daily-team-card{display:grid;grid-template-columns:minmax(0,1fr) repeat(3,74px);align-items:center;gap:6px;border:1px solid #E2E8F0;border-left:5px solid #075B35;border-radius:10px;padding:9px 11px}.daily-team-card.external{border-left-color:#0EA5E9}.daily-team-name{font-size:.65rem;font-weight:950;color:#263349}.daily-team-metric{text-align:center}.daily-team-metric small{display:block;font-size:.45rem;font-weight:900;color:#748197}.daily-team-metric strong{display:block;font-size:1.08rem;line-height:1;color:#0F172A;margin-top:4px}.daily-team-metric.neo strong{color:#0878B9}
.daily-rank-columns,.daily-rank-row{display:grid;grid-template-columns:48px minmax(190px,1fr) 62px 104px 112px 104px;align-items:center;gap:5px}
.daily-rank-columns{padding:8px 14px;background:#F8FAFC;color:#64748B;font-size:.50rem;font-weight:900;letter-spacing:.035em;text-align:center;border-bottom:1px solid #E8EDF3}.daily-rank-columns span:nth-child(2){text-align:left}
.daily-rank-row{padding:9px 14px;margin:6px 8px;border-radius:10px;background:var(--daily-color);color:var(--daily-text);box-shadow:0 2px 7px rgba(15,23,42,.10)}.daily-rank-pos{text-align:center;font-size:.77rem;font-weight:950;color:var(--daily-text)}.daily-rank-name{min-width:0}.daily-rank-name b{display:block;font-size:.79rem;color:var(--daily-text);white-space:nowrap;overflow:hidden;text-overflow:ellipsis}.daily-rank-name small{display:block;font-size:.51rem;color:var(--daily-muted);margin-top:2px}.daily-rank-emoji{text-align:center;font-size:1.45rem;line-height:1}.daily-rank-metric{text-align:center}.daily-rank-metric strong{display:block;font-size:1.15rem;line-height:1;color:var(--daily-text);font-weight:950}.daily-rank-metric small{display:none;color:var(--daily-muted)}.daily-rank-metric.today strong{font-size:1.42rem;color:var(--daily-text)}.daily-rank-metric.neo{background:rgba(255,255,255,.16);border-radius:8px;padding:7px 3px}.daily-rank-metric.neo strong{color:var(--daily-text)}
@media(max-width:600px){
 .daily-share{border-radius:13px;margin-top:3px}.daily-share-head{padding:13px 12px;align-items:flex-start}.daily-share-title{font-size:1rem}.daily-share-date{font-size:.55rem}.daily-share-kicker{font-size:.48rem}
 .daily-total{padding:8px 4px}.daily-total small{font-size:.41rem}.daily-total strong{font-size:1.05rem}
 .daily-team-totals{grid-template-columns:1fr;gap:5px;padding:7px}.daily-team-card{grid-template-columns:minmax(0,1fr) repeat(3,52px);padding:7px 8px}.daily-team-name{font-size:.57rem}.daily-team-metric small{font-size:.38rem}.daily-team-metric strong{font-size:.92rem}
 .daily-rank-columns{display:none}.daily-rank-row{grid-template-columns:27px minmax(0,1fr) 28px repeat(3,47px);gap:2px;padding:7px 4px}.daily-rank-pos{font-size:.61rem}.daily-rank-name b{font-size:.64rem}.daily-rank-name small{font-size:.40rem}.daily-rank-emoji{font-size:1.15rem}.daily-rank-emoji small{display:none}
 .daily-rank-metric{min-width:0}.daily-rank-metric strong,.daily-rank-metric.today strong{font-size:1rem}.daily-rank-metric small{display:block;font-size:.35rem;line-height:1;color:var(--daily-muted);font-weight:900;margin-top:3px}.daily-rank-metric.neo{padding:5px 1px;border-radius:6px}
}

@media(max-width:900px){
 .st-key-cdt_top_header{border-radius:18px!important;padding:18px 18px 14px!important;margin-bottom:16px!important}
 .cdt-brandline{font-size:.65rem!important;margin-bottom:8px!important}.cdt-title{font-size:1.55rem!important}.cdt-unit-emphasis{font-size:1.04rem!important;margin-top:10px!important}
 .st-key-cdt_top_header [data-testid="stPopover"]>button{min-width:145px!important;height:42px!important;min-height:42px!important;font-size:.72rem!important;padding:0 12px!important}
 .st-key-header_control_strip{margin-top:28px!important}
 .st-key-header_control_strip > div[data-testid="stHorizontalBlock"]{display:flex!important;flex-wrap:wrap!important;gap:7px 8px!important}
 .st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(1){flex:1 1 40%!important}.st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(2){flex:1 1 52%!important}
 .st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(3){flex:0 0 31%!important}.st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(4){flex:1 1 65%!important;overflow:hidden!important}
 .st-key-header_control_strip [data-testid="stSegmentedControl"]{min-height:42px!important;border-radius:10px!important}
 .st-key-header_control_strip [data-testid="stSegmentedControl"] button{min-height:42px!important;font-size:.67rem!important;padding:0 10px!important}
 .header-meta{font-size:.66rem!important;gap:6px!important;padding:0 2px!important}.header-meta-icon{font-size:.92rem!important}
 .exec-compact-grid{grid-template-columns:1fr 1fr!important;gap:8px!important;margin:0 0 12px!important}
 .exec-performance{grid-column:1/-1!important}
 .exec-compact-card{min-height:132px!important;padding:16px 16px!important;border-radius:15px!important}
 .exec-compact-title{font-size:.64rem!important;margin-bottom:18px!important}
 .exec-performance-values small,.exec-pair-values small{font-size:.54rem!important}
 .exec-performance-values strong,.exec-performance-values .exec-main-value strong,.exec-pair-values strong{font-size:1.28rem!important;margin-top:9px!important}
}
@media(max-width:430px){
 .block-container{padding-top:.25rem!important;padding-left:.55rem!important;padding-right:.55rem!important}
 .st-key-cdt_top_header{padding:14px 13px 11px!important;border-radius:15px!important;margin-top:1px!important;margin-bottom:10px!important}
 .st-key-cdt_top_header [data-testid="stHorizontalBlock"]{gap:6px!important}
 .cdt-brandline{font-size:.52rem!important}.cdt-title{font-size:1.18rem!important}.cdt-unit-emphasis{font-size:.86rem!important;margin-top:8px!important}
 .st-key-cdt_top_header [data-testid="column"]:last-child{min-width:112px!important;max-width:43%!important}
 .st-key-cdt_top_header [data-testid="stPopover"]>button{min-width:0!important;width:100%!important;height:36px!important;min-height:36px!important;font-size:.60rem!important;padding:0 8px!important;border-radius:10px!important}
 .st-key-header_control_strip{margin-top:18px!important}
 .st-key-header_control_strip > div[data-testid="stHorizontalBlock"]{gap:5px 6px!important}
 .st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(1){flex-basis:100%!important}.st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(2){flex-basis:58%!important}.st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(3){flex-basis:36%!important}.st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(4){flex-basis:100%!important}
 .st-key-header_control_strip [data-testid="stSegmentedControl"]{min-height:36px!important;border-radius:9px!important}
 .st-key-header_control_strip [data-testid="stSegmentedControl"] button{min-height:36px!important;font-size:.60rem!important;padding:0 7px!important}
 .header-meta{font-size:.57rem!important}.header-meta-icon{font-size:.80rem!important}
 .exec-compact-card{min-height:112px!important;padding:13px 12px!important;border-radius:13px!important}
 .exec-compact-title{font-size:.55rem!important;margin-bottom:13px!important}
 .exec-performance-values{grid-template-columns:1.1fr 1fr 1fr!important;gap:6px!important}.exec-pair-values{gap:5px!important}
 .exec-performance-values small,.exec-pair-values small{font-size:.45rem!important}
 .exec-performance-values strong,.exec-performance-values .exec-main-value strong,.exec-pair-values strong{font-size:1.05rem!important;margin-top:7px!important}
}

</style>"""


def weekly_current_index(cfg,max_weeks,today=None):
    """Índice visual da semana atual sem alterar a regra de cálculo das semanas."""
    today=today or date.today()
    ranges=month_weeks(int(cfg["ano"]),int(cfg["mes"]))[:max_weeks]
    if not ranges:return 0
    if today.year==int(cfg["ano"]) and today.month==int(cfg["mes"]):
        return next((i for i,(a,b) in enumerate(ranges) if a<=today<=b),max_weeks-1)
    # Competência histórica/futura: usa a data de referência apenas para escolher a aba,
    # sem interferir em nenhum cálculo de vendas ou premiação.
    ref_day=max(1,min(int(cfg.get("dia_referencia",1) or 1),ranges[-1][1].day))
    ref=date(int(cfg["ano"]),int(cfg["mes"]),ref_day)
    return next((i for i,(a,b) in enumerate(ranges) if a<=ref<=b),max_weeks-1)


def daily_performance(sales):
    sales=int(sales or 0)
    if sales>=3:return "Azul","#0891B2","😎"
    if sales==2:return "Verde","#16A34A","🙂"
    if sales==1:return "Amarelo","#F59E0B","😐"
    return "Vermelho","#DC2626","😟"


def daily_ranking_rows(team,rows,cfg,reference_day=None):
    """Monta o ranking do dia sem alterar os cálculos mensais ou semanais oficiais."""
    reference_day=reference_day or datetime.now(RECIFE_TZ).date()
    week_ranges=month_weeks(int(cfg["ano"]),int(cfg["mes"]))
    week_index=next((i for i,(start,end) in enumerate(week_ranges) if start<=reference_day<=end),None)
    last_day=week_ranges[-1][1].day if week_ranges else 1
    cutoff_day=max(1,min(int(cfg.get("dia_referencia",1) or 1),last_day))
    cutoff=date(int(cfg["ano"]),int(cfg["mes"]),cutoff_day)
    allowed_names={normalize_text(item.get("vendedor","")) for item in team}
    day_counts={name:{"sales":0,"neo":0} for name in allowed_names}

    if reference_day.year==int(cfg["ano"]) and reference_day.month==int(cfg["mes"]) and reference_day<=cutoff:
        for row in rows:
            if row.get("data_venda")!=reference_day:
                continue
            seller_key=normalize_text(row.get("vendedor",""))
            if seller_key not in day_counts:
                continue
            day_counts[seller_key]["sales"]+=1
            if normalize_text(row.get("neoenergia","")) in {"sim","1","true","neoenergia celpe"}:
                day_counts[seller_key]["neo"]+=1

    ranked=[]
    for item in team:
        seller_key=normalize_text(item.get("vendedor",""))
        weekly_sales=0
        if week_index is not None and week_index<len(item.get("semanas",[])):
            weekly_sales=int(item.get("semanas",[])[week_index] or 0)
        counts=day_counts.get(seller_key,{"sales":0,"neo":0})
        classification,color,emoji=daily_performance(counts["sales"])
        ranked.append({
            "vendedor":str(item.get("vendedor","")),
            "equipe":str(item.get("equipe","")),
            "vendas_dia":counts["sales"],
            "vendas_semana":weekly_sales,
            "neo_dia":counts["neo"],
            "classificacao":classification,
            "cor_classificacao":color,
            "emoji":emoji,
        })
    ranked.sort(key=lambda item:(-item["vendas_dia"],-item["vendas_semana"],-item["neo_dia"],normalize_text(item["vendedor"])))
    return ranked,week_index,week_ranges


def daily_team_totals(ranking):
    totals={
        "Equipe Interna":{"dia":0,"semana":0,"neo":0},
        "Equipe Externa":{"dia":0,"semana":0,"neo":0},
    }
    for item in ranking:
        team_name=item.get("equipe")
        if team_name in totals:
            totals[team_name]["dia"]+=int(item.get("vendas_dia",0) or 0)
            totals[team_name]["semana"]+=int(item.get("vendas_semana",0) or 0)
            totals[team_name]["neo"]+=int(item.get("neo_dia",0) or 0)
    return totals


def daily_ranking_html(ranking,reference_day,week_index,week_ranges):
    week_text="SEMANA FORA DA COMPETÊNCIA"
    if week_index is not None:
        start,end=week_ranges[week_index]
        week_text=f"S{week_index+1} · {start:%d/%m} A {end:%d/%m}"
    total_day=sum(item["vendas_dia"] for item in ranking)
    total_week=sum(item["vendas_semana"] for item in ranking)
    total_neo=sum(item["neo_dia"] for item in ranking)
    team_totals=daily_team_totals(ranking)
    rows_html=[]
    for pos,item in enumerate(ranking,1):
        yellow=item["classificacao"]=="Amarelo"
        text_color="#172033" if yellow else "#FFFFFF"
        muted_color="#4B5563" if yellow else "rgba(255,255,255,.82)"
        rows_html.append(
            f'<div class="daily-rank-row" style="--daily-color:{item["cor_classificacao"]};--daily-text:{text_color};--daily-muted:{muted_color}">'
            f'<div class="daily-rank-pos">{pos}º</div>'
            f'<div class="daily-rank-name"><b>{html.escape(item["vendedor"])}</b><small>{html.escape(item["equipe"])}</small></div>'
            f'<div class="daily-rank-emoji" title="{item["vendas_dia"]} vendas hoje">{item["emoji"]}</div>'
            f'<div class="daily-rank-metric today"><strong>{item["vendas_dia"]}</strong><small>HOJE</small></div>'
            f'<div class="daily-rank-metric"><strong>{item["vendas_semana"]}</strong><small>SEMANA</small></div>'
            f'<div class="daily-rank-metric neo"><strong>{item["neo_dia"]}</strong><small>NEO HOJE</small></div>'
            '</div>'
        )
    return (
        '<div class="daily-share">'
        '<div class="daily-share-head"><div><div class="daily-share-kicker">CARTÃO DE TODOS · AFOGADOS</div>'
        '<div class="daily-share-title">RANKING DE VENDAS — HOJE</div></div>'
        f'<div class="daily-share-date">{reference_day:%d/%m/%Y}</div></div>'
        '<div class="daily-share-totals">'
        f'<div class="daily-total"><small>VENDAS HOJE</small><strong>{total_day}</strong></div>'
        f'<div class="daily-total"><small>{week_text}</small><strong>{total_week}</strong></div>'
        f'<div class="daily-total neo"><small>NEO HOJE</small><strong>{total_neo}</strong></div></div>'
        '<div class="daily-team-totals">'
        f'<div class="daily-team-card"><div class="daily-team-name">EQUIPE INTERNA</div><div class="daily-team-metric"><small>HOJE</small><strong>{team_totals["Equipe Interna"]["dia"]}</strong></div><div class="daily-team-metric"><small>SEMANA</small><strong>{team_totals["Equipe Interna"]["semana"]}</strong></div><div class="daily-team-metric neo"><small>NEO HOJE</small><strong>{team_totals["Equipe Interna"]["neo"]}</strong></div></div>'
        f'<div class="daily-team-card external"><div class="daily-team-name">EQUIPE EXTERNA</div><div class="daily-team-metric"><small>HOJE</small><strong>{team_totals["Equipe Externa"]["dia"]}</strong></div><div class="daily-team-metric"><small>SEMANA</small><strong>{team_totals["Equipe Externa"]["semana"]}</strong></div><div class="daily-team-metric neo"><small>NEO HOJE</small><strong>{team_totals["Equipe Externa"]["neo"]}</strong></div></div></div>'
        '<div class="daily-rank-columns"><span>POS.</span><span>VENDEDOR</span><span>STATUS</span><span>HOJE</span><span>NA SEMANA</span><span>NEO HOJE</span></div>'
        +''.join(rows_html)+'</div>'
    )


def _daily_font(size,bold=False):
    from pathlib import Path
    bundled = Path(__file__).resolve().parent / "assets" / "fonts"
    candidates=(
        str(bundled / ("DejaVuSans-Bold.ttf" if bold else "DejaVuSans.ttf")),
        "/usr/share/fonts/truetype/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf",
        "/usr/share/fonts/dejavu/DejaVuSans-Bold.ttf" if bold else "/usr/share/fonts/dejavu/DejaVuSans.ttf",
    )
    for path in candidates:
        try:return ImageFont.truetype(path,size)
        except OSError:pass
    return ImageFont.load_default(size=size)


def _draw_daily_ordinal(draw,x,y,position,color):
    """Desenha a posição sem depender do glifo Unicode do ordinal masculino."""
    number=str(position)
    font=_daily_font(23,True)
    number_box=draw.textbbox((0,0),number,font=font)
    number_width=number_box[2]-number_box[0]
    number_x=x-(number_width+10)/2
    draw.text((number_x,y-14),number,font=font,fill=color)
    marker_x=number_x+number_width+3
    draw.ellipse((marker_x,y-12,marker_x+7,y-5),outline=color,width=2)
    draw.line((marker_x,y-2,marker_x+7,y-2),fill=color,width=2)


def _draw_daily_brand(draw,x,y):
    """Desenha CARTÃO com til explícito para não depender do suporte da fonte."""
    font=_daily_font(25,True)
    color="#91E665"
    prefix="CART"
    prefix_width=draw.textlength(prefix,font=font)
    letter_width=draw.textlength("A",font=font)
    draw.text((x,y),prefix+"A",font=font,fill=color)
    draw.text((x+prefix_width+letter_width,y),"O DE TODOS · AFOGADOS",font=font,fill=color)
    tilde_x=x+prefix_width+2
    tilde_y=y+1
    draw.line(
        (
            tilde_x,tilde_y+3,
            tilde_x+4,tilde_y,
            tilde_x+8,tilde_y,
            tilde_x+12,tilde_y+3,
            tilde_x+16,tilde_y+3,
            tilde_x+20,tilde_y,
        ),
        fill=color,
        width=2,
        joint="curve",
    )


def _fit_image_text(draw,text,font,max_width):
    """Encurta texto para caber na coluna da imagem sem invadir métricas vizinhas."""
    value=str(text or "")
    if draw.textlength(value,font=font)<=max_width:return value
    suffix="..."
    while value and draw.textlength(value+suffix,font=font)>max_width:
        value=value[:-1]
    return value.rstrip()+suffix


def _draw_daily_status_icon(draw,x,y,classification):
    """Desenha um emoji compatível com o PNG mesmo sem fonte de emojis instalada."""
    face="#FFD54A"
    ink="#172033"
    draw.ellipse((x-25,y-25,x+25,y+25),fill=face,outline="#E7A900",width=2)
    if classification=="Azul":
        draw.rounded_rectangle((x-20,y-10,x-2,y+1),radius=3,fill=ink)
        draw.rounded_rectangle((x+2,y-10,x+20,y+1),radius=3,fill=ink)
        draw.line((x-2,y-6,x+2,y-6),fill=ink,width=3)
        draw.line((x-25,y-8,x-20,y-6),fill=ink,width=3)
        draw.line((x+20,y-6,x+25,y-8),fill=ink,width=3)
        draw.arc((x-12,y-2,x+12,y+17),0,180,fill=ink,width=3)
    else:
        draw.ellipse((x-13,y-9,x-7,y-3),fill=ink)
        draw.ellipse((x+7,y-9,x+13,y-3),fill=ink)
        if classification=="Verde":
            draw.arc((x-12,y-3,x+12,y+17),0,180,fill=ink,width=3)
        elif classification=="Amarelo":
            draw.line((x-10,y+10,x+10,y+10),fill=ink,width=3)
        else:
            draw.arc((x-12,y+6,x+12,y+23),180,360,fill=ink,width=3)


def _daily_overlay_color(hex_color,opacity=.16):
    """Mistura branco à cor da linha para reproduzir o destaque translúcido do painel."""
    value=hex_color.lstrip("#")
    rgb=tuple(int(value[index:index+2],16) for index in (0,2,4))
    return tuple(round(channel*(1-opacity)+255*opacity) for channel in rgb)


def daily_ranking_png(ranking,reference_day,week_index,week_ranges,team_name=None):
    """Gera uma imagem geral ou filtrada por equipe pronta para compartilhar."""
    if team_name:
        ranking=[item for item in ranking if item.get("equipe")==team_name]
    width=1080; header_h=270; teams_h=142; columns_h=62; row_h=94; footer_h=70
    height=header_h+teams_h+columns_h+max(1,len(ranking))*row_h+footer_h
    image=Image.new("RGB",(width,height),"#F4F7FB"); draw=ImageDraw.Draw(image)
    draw.rectangle((0,0,width,header_h),fill="#075B35")
    _draw_daily_brand(draw,56,38)
    ranking_title=f"RANKING {team_name.upper()} - HOJE" if team_name else "RANKING DE VENDAS - HOJE"
    draw.text((56,78),ranking_title,font=_daily_font(48,True),fill="#FFFFFF")
    draw.text((width-56,48),reference_day.strftime("%d/%m/%Y"),font=_daily_font(27,True),fill="#E7F7EE",anchor="ra")
    total_day=sum(item["vendas_dia"] for item in ranking); total_week=sum(item["vendas_semana"] for item in ranking); total_neo=sum(item["neo_dia"] for item in ranking)
    if week_index is not None:
        start,end=week_ranges[week_index]; week_label=f"S{week_index+1} · {start:%d/%m} A {end:%d/%m}"
    else:week_label="SEMANA"
    cards=(("VENDAS HOJE",total_day),(week_label,total_week),("NEO HOJE",total_neo))
    for idx,(label,value) in enumerate(cards):
        left=56+idx*326; right=left+300
        draw.rounded_rectangle((left,160,right,244),radius=13,fill="#FFFFFF" if idx<2 else "#EAF7FD")
        draw.text(((left+right)//2,178),label,font=_daily_font(18,True),fill="#64748B",anchor="ma")
        draw.text(((left+right)//2,205),str(value),font=_daily_font(34,True),fill="#075B35" if idx<2 else "#0878B9",anchor="ma")
    team_totals=daily_team_totals(ranking)
    team_cards=((team_name,"#075B35" if team_name=="Equipe Interna" else "#0EA5E9"),) if team_name else (("Equipe Interna","#075B35"),("Equipe Externa","#0EA5E9"))
    for idx,(card_team_name,tone) in enumerate(team_cards):
        left=56 if team_name else 56+idx*490
        right=1022 if team_name else left+466
        top=header_h+22; bottom=header_h+116
        draw.rounded_rectangle((left,top,right,bottom),radius=13,fill="#FFFFFF",outline="#DDE5EE",width=2)
        draw.rounded_rectangle((left,top,left+9,bottom),radius=5,fill=tone)
        draw.text((left+28,top+17),card_team_name.upper(),font=_daily_font(19,True),fill="#263349")
        metrics=((right-205,"HOJE","dia","#172033"),(right-120,"SEMANA","semana","#172033"),(right-38,"NEO HOJE","neo","#0878B9"))
        for metric_x,label,key,value_color in metrics:
            draw.text((metric_x,top+17),label,font=_daily_font(13,True),fill="#748197",anchor="ma")
            draw.text((metric_x,top+43),str(team_totals[card_team_name][key]),font=_daily_font(29,True),fill=value_color,anchor="ma")
    columns_top=header_h+teams_h
    draw.rectangle((34,columns_top,width-34,columns_top+columns_h),fill="#E9EFF5")
    columns=((58,"POS.","la"),(135,"VENDEDOR","la"),(650,"STATUS","ma"),(760,"HOJE","ma"),(880,"NA SEMANA","ma"),(1010,"NEO HOJE","ma"))
    for x,label,anchor in columns:draw.text((x,columns_top+21),label,font=_daily_font(18,True),fill="#536176",anchor=anchor)
    y=columns_top+columns_h
    for pos,item in enumerate(ranking,1):
        fill=item["cor_classificacao"]
        text_fill="#172033" if item["classificacao"]=="Amarelo" else "#FFFFFF"
        muted_fill="#4B5563" if item["classificacao"]=="Amarelo" else "#E8EEF5"
        draw.rounded_rectangle((34,y,width-34,y+row_h-8),radius=18,fill=fill)
        _draw_daily_ordinal(draw,78,y+45,pos,text_fill)
        name=item["vendedor"] if len(item["vendedor"])<=34 else item["vendedor"][:31]+"..."
        draw.text((135,y+20),name,font=_daily_font(23,True),fill=text_fill)
        draw.text((135,y+53),item["equipe"],font=_daily_font(17),fill=muted_fill)
        _draw_daily_status_icon(draw,650,y+46,item["classificacao"])
        draw.text((760,y+25),str(item["vendas_dia"]),font=_daily_font(36,True),fill=text_fill,anchor="ma")
        draw.text((880,y+25),str(item["vendas_semana"]),font=_daily_font(32,True),fill=text_fill,anchor="ma")
        neo_left,neo_right=974,1042
        draw.rounded_rectangle((neo_left,y+17,neo_right,y+72),radius=10,fill=_daily_overlay_color(fill))
        draw.text(((neo_left+neo_right)//2,y+27),str(item["neo_dia"]),font=_daily_font(31,True),fill=text_fill,anchor="ma")
        y+=row_h
    draw.text((width//2,height-39),"PAINEL COMERCIAL · AFOGADOS",font=_daily_font(18,True),fill="#758397",anchor="ma")
    output=io.BytesIO(); image.save(output,format="PNG",optimize=True); return output.getvalue()

def weekly_tiers(cfg):
    return sorted(cfg.get("premiacao_semanal",[]),key=lambda x:int(x.get("vendas",0)))

def weekly_game_level(sales,cfg):
    tiers=weekly_tiers(cfg)
    conquered=[i for i,t in enumerate(tiers) if sales>=int(t.get("vendas",0)) and float(t.get("premio",0) or 0)>0]
    if not conquered:return 0
    idx=conquered[-1]
    if len(tiers)<=1:return 1
    # Escala proporcional 1..6; primeira faixa=1 e maior faixa=6.
    return max(1,min(6,1+int(idx*5/(len(tiers)-1))))

def weekly_next_goal(sales,cfg):
    # Campanha Black Zerada: 23 a 29/11/2026.
    # Nesta semana, 12 vendas atingem o teto de R$ 100, sem novas faixas.
    today=datetime.now(RECIFE_TZ).date()
    black_week_start=date(2026,11,23)
    black_week_end=date(2026,11,29)
    if black_week_start<=today<=black_week_end and int(sales or 0)>=12:
        return None
    tiers=weekly_tiers(cfg)
    nxt=next((t for t in tiers if int(t.get("vendas",0))>sales),None)
    if not nxt:return None
    target=int(nxt.get("vendas",0)); prize=float(nxt.get("premio",0) or 0)
    return {"target":target,"missing":max(0,target-sales),"prize":prize}

def weekly_week_labels(cfg,max_weeks,current_index):
    labels=[]
    for i in range(max_weeks):
        if i<current_index: labels.append(f"✓ S{i+1}")
        elif i==current_index: labels.append(f"● S{i+1}")
        else: labels.append(f"S{i+1}")
    return labels

def weekly_rank_gamified_html(team,week_index,cfg,is_current):
    ranked=sorted(team,key=lambda x:((x.get("semanas",[])[week_index] if week_index<len(x.get("semanas",[])) else 0),(x.get("premios",[])[week_index] if week_index<len(x.get("premios",[])) else 0)),reverse=True)
    rows=[]
    for pos,x in enumerate(ranked,1):
        sales=int(x.get("semanas",[])[week_index] if week_index<len(x.get("semanas",[])) else 0)
        prize=float(x.get("premios",[])[week_index] if week_index<len(x.get("premios",[])) else 0)
        level=weekly_game_level(sales,cfg) if prize>0 else 0
        emojis='🤑'*level
        target=''
        if is_current:
            nxt=weekly_next_goal(sales,cfg)
            if nxt:
                target=f'<div class="weekly-target">🎯 Faltam <b>{nxt["missing"]}</b> vendas para <b>{money(nxt["prize"])}</b></div>'
            else:
                target='<div class="weekly-target max">🏆 Maior premiação atingida</div>'
        rows.append(
            '<div class="weekly-game-card">'
            f'<div class="weekly-game-head"><span class="weekly-pos">{pos}º</span><b>{html.escape(str(x.get("vendedor","")))}</b><span class="weekly-money-emoji">{emojis}</span></div>'
            f'<div class="weekly-game-main"><div><strong>{sales}</strong><small>VENDAS</small></div><div class="weekly-prize"><strong>{money(prize)}</strong><small>SEMANAL</small></div></div>'
            f'{target}</div>'
        )
    return '<div class="weekly-game-list">'+''.join(rows)+'</div>'


def weekly_sales_classification(sales,week_start,week_end,cfg,reference_day=None):
    """Aplica os mesmos cortes de projeção semanal usados na Conciliação."""
    reference_day=reference_day or datetime.now(RECIFE_TZ).date()
    elapsed_end=min(reference_day,week_end)
    elapsed=sum(1 for offset in range(max(0,(elapsed_end-week_start).days+1))
                if (week_start+timedelta(days=offset)).weekday()!=6) if elapsed_end>=week_start else 0
    total=sum(1 for offset in range(max(0,(week_end-week_start).days+1))
              if (week_start+timedelta(days=offset)).weekday()!=6)
    projection=(float(sales)*total/elapsed) if elapsed else float(sales)
    tiers=weekly_tiers(cfg)
    goal=int(tiers[0].get("vendas",0)) if tiers else 0
    attainment=(projection/goal*100) if goal else 0
    if attainment>=101:return "AZUL","#0891B2"
    if attainment>=100:return "VERDE","#16A34A"
    if attainment>=50:return "AMARELO","#F59E0B"
    return "VERMELHO","#DC2626"

def weekly_prize_ranking_png(team,week_index,cfg):
    """Gera o ranking semanal comercial no padrão visual compartilhado com a Conciliação."""
    ranked=sorted(
        team,
        key=lambda x:(
            x.get("semanas",[])[week_index] if week_index<len(x.get("semanas",[])) else 0,
            x.get("premios",[])[week_index] if week_index<len(x.get("premios",[])) else 0,
        ),
        reverse=True,
    )
    week_ranges=month_weeks(int(cfg["ano"]),int(cfg["mes"]))
    week_start,week_end=week_ranges[week_index]
    rows=[]
    for item in ranked:
        sales=int(item.get("semanas",[])[week_index] if week_index<len(item.get("semanas",[])) else 0)
        prize=float(item.get("premios",[])[week_index] if week_index<len(item.get("premios",[])) else 0)
        classification,classification_color=weekly_sales_classification(sales,week_start,week_end,cfg)
        rows.append({
            "vendedor":str(item.get("vendedor","")),
            "equipe":str(item.get("equipe","")),
            "vendas":sales,
            "premio":prize,
            "classificacao":classification,
            "cor_classificacao":classification_color,
        })

    # Mesma estrutura-base do PNG semanal da Conciliação.
    width=1080
    header_h=205
    summary_h=112
    columns_h=54
    row_h=146
    footer_h=60
    height=header_h+summary_h+columns_h+max(1,len(rows))*row_h+footer_h
    image=Image.new("RGB",(width,height),"#F4F7FB")
    draw=ImageDraw.Draw(image)

    draw.rectangle((0,0,width,header_h),fill="#075B35")
    _draw_daily_brand(draw,52,28)
    draw.text((52,78),"RANKING COMERCIAL - SEMANAL",font=_daily_font(42,True),fill="#FFFFFF")
    draw.text((52,132),f"S{week_index+1} · {week_start:%d/%m/%Y} A {week_end:%d/%m/%Y}",font=_daily_font(22),fill="#DDF3E8")
    draw.text((width-52,38),f"{week_end:%d/%m/%Y}",font=_daily_font(22,True),fill="#E7F7EE",anchor="ra")

    total_sales=sum(item["vendas"] for item in rows)
    total_prize=sum(item["premio"] for item in rows)
    awarded=sum(1 for item in rows if item["premio"]>0)
    summary_top=header_h+16
    card_gap=14
    card_w=(width-104-card_gap*2)//3
    cards=(
        ("VENDAS NA SEMANA",str(total_sales)),
        ("VENDEDORES PREMIADOS",str(awarded)),
        ("TOTAL EM PRÊMIOS",money(total_prize)),
    )
    for idx,(label,value) in enumerate(cards):
        left=52+idx*(card_w+card_gap)
        right=left+card_w
        draw.rounded_rectangle((left,summary_top,right,summary_top+78),radius=12,fill="#FFFFFF",outline="#DDE5EE",width=1)
        draw.text(((left+right)//2,summary_top+15),label,font=_daily_font(15,True),fill="#64748B",anchor="ma")
        value_size=27 if idx==2 else 31
        value_color="#075B35" if idx<2 else "#0878B9"
        draw.text(((left+right)//2,summary_top+41),value,font=_daily_font(value_size,True),fill=value_color,anchor="ma")

    columns_top=header_h+summary_h
    draw.rectangle((32,columns_top,width-32,columns_top+columns_h),fill="#E9EFF5")
    columns=((56,"POS.","la"),(128,"VENDEDOR","la"),(610,"EQUIPE","ma"),(790,"VENDAS","ma"),(910,"PREMIAÇÃO","ma"))
    for x,label,anchor in columns:
        draw.text((x,columns_top+17),label,font=_daily_font(17,True),fill="#536176",anchor=anchor)

    y=columns_top+columns_h
    medal_colors=("#F5B301","#94A3B8","#B7791F")
    for pos,item in enumerate(rows,1):
        draw.rounded_rectangle((32,y+4,width-32,y+row_h-8),radius=17,fill="#FFFFFF",outline="#DDE5EE",width=1)
        accent=item["cor_classificacao"]
        draw.rounded_rectangle((32,y+4,40,y+row_h-8),radius=4,fill=accent)
        position_color=medal_colors[pos-1] if pos<=3 else "#64748B"
        _draw_daily_ordinal(draw,72,y+43,pos,position_color)

        name_font=_daily_font(23,True)
        name=_fit_image_text(draw,item["vendedor"],name_font,390)
        draw.text((128,y+18),name,font=name_font,fill="#172033")
        draw.text((128,y+53),f"CLASSIFICAÇÃO: {item['classificacao']}",
                  font=_daily_font(14,True),fill=item["cor_classificacao"])
        next_goal=weekly_next_goal(item["vendas"],cfg)
        if next_goal:
            status=f"FALTAM {next_goal['missing']} VENDAS PARA {money(next_goal['prize'])}"
            status_color="#08733F"
        else:
            status="FAIXA MÁXIMA ALCANÇADA"
            status_color="#B7791F"
        status_box=(128,y+86,1018,y+128)
        draw.rounded_rectangle(status_box,radius=9,fill="#F1F5F9",outline="#DCE5EC",width=1)
        status_font=_daily_font(15,True)
        status=_fit_image_text(draw,status,status_font,850)
        draw.text(((status_box[0]+status_box[2])//2,y+98),status,font=status_font,fill=status_color,anchor="ma")

        draw.text((610,y+35),item["equipe"],font=_daily_font(18,True),fill="#536176",anchor="ma")
        draw.text((790,y+29),str(item["vendas"]),font=_daily_font(31,True),fill="#172033",anchor="ma")

        prize_left,prize_right=842,1018
        prize_fill="#E8F7EE" if item["premio"]>0 else "#F1F5F9"
        prize_color="#08733F" if item["premio"]>0 else "#64748B"
        draw.rounded_rectangle((prize_left,y+20,prize_right,y+76),radius=10,fill=prize_fill)
        draw.text(((prize_left+prize_right)//2,y+34),money(item["premio"]),font=_daily_font(22,True),fill=prize_color,anchor="ma")
        y+=row_h

    if not rows:
        draw.text((52,columns_top+86),"Nenhum vendedor habilitado.",font=_daily_font(25,True),fill="#64748B")

    draw.text((width//2,height-33),"PAINEL COMERCIAL · AFOGADOS",font=_daily_font(17,True),fill="#758397",anchor="ma")
    output=io.BytesIO()
    image.save(output,format="PNG",optimize=True)
    return output.getvalue()

def weekly_management_table_html(team,max_weeks):
    heads=['VENDEDOR']
    for i in range(max_weeks):heads += [f'S{i+1} VENDAS',f'S{i+1} VALOR']
    rows=[]
    for x in sorted(team,key=lambda z:normalize_text(z.get("vendedor",""))):
        cells=[html.escape(str(x.get("vendedor","")))]
        for i in range(max_weeks):
            qty=x.get("semanas",[])[i] if i<len(x.get("semanas",[])) else 0
            prize=x.get("premios",[])[i] if i<len(x.get("premios",[])) else 0
            cells += [str(qty),money(prize)]
        rows.append('<tr>'+''.join(f'<td>{c}</td>' for c in cells)+'</tr>')
    return '<div class="weekly-management-table"><table><thead><tr>'+''.join(f'<th>{h}</th>' for h in heads)+'</tr></thead><tbody>'+''.join(rows)+'</tbody></table></div>'


def render_login(st,cfg):
    st.markdown('<div class="login-shell"><div class="login-card"><div class="login-brand">PAINEL COMERCIAL — AFOGADOS</div><div class="login-title">Acesso ao painel</div><div class="login-sub">Informe seu primeiro e segundo nome para continuar.</div></div></div>',unsafe_allow_html=True)
    with st.form("dashboard_login",clear_on_submit=False):
        name=st.text_input("Primeiro e segundo nome",placeholder="")
        submitted=st.form_submit_button("ENTRAR",use_container_width=True)
    if submitted:
        display,status=authenticate_dashboard_name(cfg,name)
        if status=="ok":
            st.session_state.dashboard_autenticado=True
            st.session_state.dashboard_usuario=display
            token=issue_dashboard_token(st,display)
            if token:
                st.session_state.dashboard_auth_token=token
                st.query_params["auth"]=token
            st.rerun()
        else:
            st.error("Usuário não autorizado. Informe o primeiro e o segundo nome cadastrados.")

def open_seller_dialog(st,x):
    @st.dialog(x["vendedor"],width="large")
    def _dialog():
        status,c,_=performance(x["media"])
        st.markdown(f'<div class="seller-dialog-meta" style="--seller-color:{c}"><span>{html.escape(x.get("equipe","Equipe Interna"))}</span><b>Performance {status}</b></div>',unsafe_allow_html=True)
        st.markdown(seller_kpis_html(x),unsafe_allow_html=True)
        if st.button("FECHAR",key="close_seller_dialog",use_container_width=True):
            st.session_state.pop("seller_detail",None)
            st.rerun()
    _dialog()

def render_management(st,base,current_rows,current_cfg,metadata):
    st.markdown('<div class="section">GESTÃO · ACESSO RESTRITO</div>',unsafe_allow_html=True)
    if not st.session_state.get("gestor_autenticado"):
        password=manager_password(st)
        if not password:st.error("A senha do gestor não foi configurada. Defina GESTOR_SENHA nos Secrets do Streamlit."); return
        supplied=st.text_input("Senha do gestor",type="password")
        if st.button("ENTRAR NA GESTÃO"):
            if hmac.compare_digest(supplied,password):st.session_state.gestor_autenticado=True; st.rerun()
            else:st.error("Senha inválida.")
        return

    if remote_persistence_enabled():
        st.success("ARMAZENAMENTO PERMANENTE ATIVO · os dados não serão apagados quando o painel reiniciar.")
    else:
        st.error("ARMAZENAMENTO PERMANENTE INATIVO · configure PAINEL_STORAGE_TOKEN nos Secrets do Streamlit antes de atualizar o painel.")
    st.info("HISTÓRICO DIÁRIO ATIVO: envie somente o relatório do dia anterior. Se uma data já existir, ela será substituída; os demais dias permanecerão acumulados.")
    uploaded=st.file_uploader("IMPORTAR RELATÓRIO DIÁRIO",type=["xlsx","csv"],key="gestao_upload")
    rows=current_rows; cfg=merge_registry(base,current_cfg); source=metadata.get("arquivo","base atual")
    rows,history=ensure_import_history(rows,list(metadata.get("historico_importacoes",[]))); imported_days=[]; pending_import_id=None; pending_import_count=0; pending_seller_count=0
    if uploaded:
        try:
            raw=rows_from_xlsx(uploaded.getvalue()) if uploaded.name.lower().endswith(".xlsx") else rows_from_csv(uploaded.getvalue())
            incoming,_=canonicalize(raw,base)
            pending_import_id=str(uuid.uuid4())
            for row in incoming:row["importacao_id"]=pending_import_id
            if metadata.get("demonstracao"):rows=[]; history=[]
            imported_days=sorted({x["data_venda"] for x in incoming})
            history=mark_replaced_imports(history,imported_days)
            rows,imported_days=merge_daily_history(rows,incoming)
            pending_import_count=len(incoming); pending_seller_count=len({normalize_text(x["vendedor"]) for x in incoming})
            ref=max(imported_days); month_rows=[x for x in rows if x["data_venda"].year==ref.year and x["data_venda"].month==ref.month]
            # A importação atualiza vendas, mas o cadastro administrativo existente é a fonte de verdade.
            # prepare_config apenas acrescenta nomes novos encontrados no relatório e preserva os campos
            # dos vendedores já configurados (equipe, ativo, categoria, vínculo e meta).
            preserved_cfg=merge_registry(base,current_cfg)
            cfg=prepare_config(preserved_cfg,month_rows,ref.month,ref.year)
            cfg["meta_padrao_vendedor"]=int(preserved_cfg.get("meta_padrao_vendedor",70) or 70)
            cfg["dia_referencia"]=max(x["data_venda"].day for x in month_rows); source=uploaded.name
        except Exception as exc:st.error(f"O relatório não pôde ser validado: {exc}"); return
    month_rows=[x for x in rows if x["data_venda"].year==cfg["ano"] and x["data_venda"].month==cfg["mes"]]
    dates=[x["data_venda"] for x in month_rows] or [date(cfg["ano"],cfg["mes"],1)]
    unknown=sum(not x.get("classificado",True) for x in cfg["vendedores"]); local=sum(x.get("pertence_franquia",False) for x in cfg["vendedores"])
    cards(st,[("PERÍODO",f"{min(dates):%d/%m/%Y} a {max(dates):%d/%m/%Y}","cyan","Histórico acumulado"),("VENDAS ACUMULADAS",len(month_rows),"green","Competência atual"),("VENDEDORES",len(cfg["vendedores"]),"cyan",f"{local} locais"),("NÃO CLASSIFICADOS",unknown,"yellow","Revisar abaixo")])
    if uploaded and imported_days:st.success("Datas detectadas no novo arquivo: "+", ".join(d.strftime("%d/%m/%Y") for d in imported_days))
    if unknown:st.warning(f"{unknown} vendedores aguardam classificação. Eles ficam em OUTROS CANAIS até você classificá-los/ativá-los corretamente.")

    st.markdown("#### PERÍODO DE REFERÊNCIA")
    month_names=("Janeiro","Fevereiro","Março","Abril","Maio","Junho","Julho","Agosto","Setembro","Outubro","Novembro","Dezembro")
    st.info(f'{month_names[int(cfg["mes"])-1]} / {cfg["ano"]} · cálculos de dias, semanas e projeções continuam usando a lógica atual do sistema.')

    # Metas gerenciais. A meta da empresa mantém a mesma variável já usada nos cálculos;
    # as metas de equipe são apenas novos parâmetros de acompanhamento visual.
    meta_col1,meta_col2,meta_col3=st.columns(3)
    cfg["meta_empresa"]=int(meta_col1.number_input("Meta do mês",min_value=0,value=int(cfg.get("meta_empresa",0)),step=1,key="gestao_meta_empresa"))
    cfg["meta_equipe_interna"]=int(meta_col2.number_input("Meta Equipe Interna",min_value=0,value=int(cfg.get("meta_equipe_interna",0)),step=1,key="gestao_meta_equipe_interna"))
    cfg["meta_equipe_externa"]=int(meta_col3.number_input("Meta Equipe Externa",min_value=0,value=int(cfg.get("meta_equipe_externa",0)),step=1,key="gestao_meta_equipe_externa"))

    sales_by_seller={}
    for row in month_rows:
        key=normalize_text(row.get("vendedor",""))
        if key:sales_by_seller[key]=sales_by_seller.get(key,0)+1

    with st.form("gestao_config"):
        st.markdown("#### GESTÃO DE VENDEDORES")
        st.caption("Configurações já salvas são preservadas nas próximas importações. Vendedores novos aparecem abaixo para configuração.")
        st.markdown("""<style>
/* GESTÃO DE VENDEDORES EM LINHAS COMPACTAS - somente layout */
.st-key-seller_management_header{margin:.15rem 0 .05rem!important}
[class*="st-key-seller_line_"]{border-bottom:1px solid #E2E8F0!important;margin:0!important;padding:2px 0!important}
[class*="st-key-seller_line_"] [data-testid="stHorizontalBlock"]{align-items:center!important;gap:.35rem!important}
[class*="st-key-seller_line_"] [data-testid="stMarkdownContainer"] p{margin:0!important;line-height:1.05!important;font-size:.76rem!important}
[class*="st-key-seller_line_"] [data-testid="stSelectbox"],
[class*="st-key-seller_line_"] [data-testid="stCheckbox"]{margin:0!important;padding:0!important}
[class*="st-key-seller_line_"] [data-baseweb="select"]>div{min-height:30px!important;height:30px!important;font-size:.72rem!important}
[class*="st-key-seller_line_"] label{font-size:.64rem!important;margin:0!important}
@media(max-width:700px){
 [class*="st-key-seller_line_"] [data-testid="stHorizontalBlock"]{display:grid!important;grid-template-columns:minmax(0,1fr) 70px!important;gap:3px 6px!important}
 [class*="st-key-seller_line_"] [data-testid="column"]{width:100%!important;min-width:0!important;max-width:none!important}
 [class*="st-key-seller_line_"] [data-testid="column"]:nth-child(3){grid-column:1!important}
 [class*="st-key-seller_line_"] [data-testid="column"]:nth-child(4){grid-column:2!important}
}
</style>""",unsafe_allow_html=True)

        # Um único valor administrativo é aplicado igualmente a todos os vendedores ativos.
        default_meta=int(cfg.get("meta_padrao_vendedor",next((x.get("meta_individual",70) for x in cfg.get("vendedores",[]) if x.get("ativo",False)),70)) or 70)
        meta_col,meta_note=st.columns([1.2,3.8],vertical_alignment="bottom")
        meta_padrao=int(meta_col.number_input("META MENSAL POR VENDEDOR",min_value=0,value=default_meta,step=1,key="gestao_meta_padrao_vendedor"))
        meta_note.caption("Ao salvar, este mesmo valor será aplicado a todos os vendedores ativos. Não é dividido entre a equipe.")
        cfg["meta_padrao_vendedor"]=meta_padrao

        with st.container(key="seller_management_header"):
            h1,h2,h3,h4=st.columns([3.6,.8,2.0,1.55],vertical_alignment="center")
            h1.markdown("**VENDEDOR**"); h2.markdown("**VENDAS**"); h3.markdown("**EQUIPE**"); h4.markdown("**DASHBOARD / RANKING**")

        for i,seller in enumerate(cfg["vendedores"]):
            key=normalize_text(seller.get("vendedor","")); qty=sales_by_seller.get(key,0)
            with st.container(key=f"seller_line_{i}"):
                name_col,sales_col,team_col,active_col=st.columns([3.6,.8,2.0,1.55],vertical_alignment="center")
                name_col.markdown(f'**{html.escape(str(seller["vendedor"]))}**',unsafe_allow_html=True)
                sales_col.markdown(f'**{qty}**')
                current_team=normalized_team(seller.get("equipe"),seller)
                seller["equipe"]=team_col.selectbox("Equipe",TEAM_OPTIONS,index=TEAM_OPTIONS.index(current_team),key=f"geq{i}",label_visibility="collapsed")
                was_active=bool(seller.get("ativo",False))
                seller["ativo"]=active_col.checkbox("Exibir",was_active,key=f"gat{i}")
                if seller["ativo"]:
                    seller["pertence_franquia"]=True
                    seller["meta_individual"]=meta_padrao
                    if normalize_text(seller.get("categoria")) in {"canal nacional",""}:seller["categoria"]="Vendedor"
                seller["classificado"]=True
        confirmed=st.form_submit_button("SALVAR CONFIGURAÇÕES",use_container_width=True)

    st.markdown("#### RELATÓRIO GERAL DA EQUIPE")
    try:
        management_summary,management_days,management_elapsed,management_official=summarize(rows,cfg)
        apply_team_labels(management_summary,cfg)
        management_team=regular(management_summary)
        general_book=general_report_xlsx_bytes(management_team,management_days)
        validate_xlsx_bytes(general_book,"RELATORIO GERAL")
        st.download_button("BAIXAR RELATÓRIO GERAL DA EQUIPE (EXCEL)",general_book,"Relatorio_Geral_Equipe_Afogados.xlsx","application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",use_container_width=True,key="gestao_download_relatorio_geral")
    except Exception as exc:
        st.error(f"Não foi possível gerar o Relatório Geral em Excel: {exc}")

    st.markdown("#### HISTÓRICO SEMANAL INDIVIDUAL")
    try:
        if 'management_summary' not in locals():
            management_summary,management_days,management_elapsed,management_official=summarize(rows,cfg)
            apply_team_labels(management_summary,cfg)
        management_team=regular(management_summary)
        management_max_weeks=max((len(x.get("semanas",[])) for x in management_team),default=0)
        if management_max_weeks:
            management_sellers=[x["vendedor"] for x in sorted(management_team,key=lambda z:normalize_text(z["vendedor"]))]
            chosen=st.selectbox("Vendedor",["SELECIONE UM VENDEDOR"]+management_sellers,key="gestao_weekly_seller")
            if chosen!="SELECIONE UM VENDEDOR":
                selected=next((x for x in management_team if x["vendedor"]==chosen),None)
                if selected:st.markdown(weekly_seller_history_html(selected),unsafe_allow_html=True)
        else:st.caption("Sem dados semanais nesta competência.")
    except Exception as exc:
        st.error(f"Não foi possível montar o histórico semanal individual: {exc}")

    st.markdown("#### PREMIAÇÕES E CENÁRIOS")
    st.caption("Visão restrita à Gestão. Os valores abaixo reutilizam exatamente os mesmos cálculos já existentes no sistema.")
    try:
        if 'management_summary' not in locals():
            management_summary,management_days,management_elapsed,management_official=summarize(rows,cfg)
            apply_team_labels(management_summary,cfg)
            management_team=regular(management_summary)
        management_total=sum(x["vendas"] for x in management_summary)
        management_projection=sum(x["projecao"] for x in management_summary)
        management_projected="maior_ou_igual_1000" if management_projection>=cfg["limite_cenario_maior"] else "abaixo_1000"
        cards(st,[("CENÁRIO ATUAL","≥ 1.000" if management_official=="maior_ou_igual_1000" else "< 1.000","cyan",f"{management_total} vendas"),("CENÁRIO PROJETADO","≥ 1.000" if management_projected=="maior_ou_igual_1000" else "< 1.000","yellow",f"{management_projection} vendas"),("PREMIAÇÃO BASE ATUAL",money(sum(x["base"] for x in management_team)),"cyan",""),("PREMIAÇÃO PROJETADA",money(sum(x["comissao_proj"] for x in management_team)),"yellow","Base projetada"),("BÔNUS (SE) 100% ADIM",money(sum(x["bonus_adim_proj"] for x in management_team)),"green",""),("SEMANAIS ACUMULADOS",money(sum(x["premio_total"] for x in management_team)),"cyan",""),("TOTAL VAR. PROJETADO",money(sum(x["total_variavel_proj"] for x in management_team)),"yellow","")])
        st.dataframe([{"Vendedor":x["vendedor"],"Vendas":x["vendas"],"Projeção":x["projecao"],"Mínimo":x["minimo"],"R$/venda":x["taxa"],"Base atual":x["base"],"Premiação projetada":x["comissao_proj"],"BÔNUS (SE) 100% ADIM":x["bonus_adim_proj"],"Semanais":x["premio_total"],"Total atual":x["total"],"Total var. projetado":x["total_variavel_proj"]} for x in sorted(management_team,key=lambda x:(x["vendas"],x["projecao"]),reverse=True)],use_container_width=True,hide_index=True)
    except Exception as exc:
        st.error(f"Não foi possível montar a área de Premiações: {exc}")

    if confirmed:
        if imported_days and pending_import_id:
            history.append({"importacao_id":pending_import_id,"data_importacao":datetime.now(RECIFE_TZ).isoformat(timespec="seconds"),"arquivo":source,"dias":[d.isoformat() for d in imported_days],"registros_arquivo":pending_import_count,"vendedores":pending_seller_count,"usuario":st.session_state.get("dashboard_usuario","") or "","status":"Ativa"}); history=history[-180:]
        report_updated_at=datetime.now(RECIFE_TZ) if imported_days else datetime.fromisoformat(metadata["atualizado_em"])
        save_published(rows,cfg,source,history,updated_at=report_updated_at); st.success("Histórico atualizado e dashboard publicado."); st.rerun()
    if st.session_state.pop("import_delete_flash",None):st.success(st.session_state.pop("import_delete_flash_text","Importação excluída com sucesso."))
    if history:
        st.markdown("#### HISTÓRICO DE IMPORTAÇÕES")
        st.caption("Importações recentes. Abra um registro somente quando precisar consultar detalhes ou excluir um lote ativo.")
        for h in reversed(history[-30:]):
            status=h.get("status","Ativa"); import_id=h.get("importacao_id",""); days=", ".join(h.get("dias",[])); regs=int(h.get("registros_arquivo",0) or 0); sellers_count=int(h.get("vendedores",0) or 0)
            imported_at=h.get("data_importacao","").replace("T"," ")
            file_name=h.get("arquivo","Importação")
            summary=f'{file_name} · {imported_at[:16] or "—"} · {regs} vendas · {status}'
            with st.expander(summary,expanded=False):
                a,b=st.columns(2,gap="small")
                a.markdown(f'**Período:** {days or "—"}')
                a.caption(f'Usuário: {h.get("usuario","") or "—"}')
                b.markdown(f'**Vendas:** {regs} · **Vendedores:** {sellers_count}')
                b.caption(f'Status: {status}')
                if status=="Ativa" and import_id:
                    if st.button("EXCLUIR IMPORTAÇÃO",key=f'del_import_{import_id}',type="secondary"):
                        st.session_state["confirm_delete_import_id"]=import_id; st.rerun()
                elif status=="Substituída":
                    st.caption("Substituída por uma importação posterior do mesmo dia; sem vendas ativas no dashboard.")
                else:
                    st.caption("Importação excluída; nenhuma venda deste lote permanece ativa.")

        confirm_id=st.session_state.get("confirm_delete_import_id")
        target=next((h for h in history if h.get("importacao_id")==confirm_id and h.get("status")=="Ativa"),None) if confirm_id else None
        if target:
            affected=[x for x in rows if x.get("importacao_id")==confirm_id]
            affected_sellers=len({normalize_text(x.get("vendedor")) for x in affected})
            @st.dialog("Confirmar exclusão da importação")
            def _confirm_delete_import():
                st.warning(f'Tem certeza de que deseja excluir esta importação? Serão removidas {len(affected)} vendas referentes a {", ".join(target.get("dias",[])) or "este lote"} e todos os indicadores serão recalculados.')
                a,b=st.columns(2)
                if a.button("CANCELAR",use_container_width=True):
                    st.session_state.pop("confirm_delete_import_id",None); st.rerun()
                if b.button("CONFIRMAR EXCLUSÃO",type="primary",use_container_width=True):
                    new_rows=[x for x in rows if x.get("importacao_id")!=confirm_id]
                    target["status"]="Excluída"; target["data_exclusao"]=datetime.now().isoformat(timespec="seconds"); target["excluido_por"]=st.session_state.get("dashboard_usuario","") or ""
                    remaining_month=[x for x in new_rows if x["data_venda"].year==cfg["ano"] and x["data_venda"].month==cfg["mes"]]
                    if remaining_month:cfg["dia_referencia"]=max(x["data_venda"].day for x in remaining_month)
                    else:cfg["dia_referencia"]=1
                    save_published(new_rows,cfg,metadata.get("arquivo","base atual"),history)
                    st.session_state.pop("confirm_delete_import_id",None)
                    st.session_state["import_delete_flash"]=True
                    st.session_state["import_delete_flash_text"]=f'IMPORTAÇÃO EXCLUÍDA COM SUCESSO · {len(affected)} vendas removidas · {affected_sellers} vendedores impactados · dashboard recalculado.'
                    st.rerun()
            _confirm_delete_import()
    if st.button("SAIR DA GESTÃO"):st.session_state.gestor_autenticado=False; st.rerun()

def render_app():
    import streamlit as st
    st.set_page_config(page_title="Painel Comercial — Afogados",page_icon="📊",layout="wide",initial_sidebar_state="collapsed")
    configure_remote_persistence(st)
    st.markdown(CSS,unsafe_allow_html=True)
    st.markdown("""<style>
.exec-performance-values strong,.exec-performance-values .exec-main-value strong{font-size:clamp(2.25rem,3.2vw,3.7rem)!important;font-weight:900!important;line-height:.95!important;letter-spacing:-.035em!important}
.seller-commercial-single{background:#fff;border:1px solid var(--line);border-radius:12px;padding:12px 14px;margin-top:12px;min-width:0;overflow:hidden}
.seller-commercial-title{font-size:.72rem;font-weight:900;letter-spacing:.08em;color:#475569;margin:0 0 10px}
.seller-commercial-metrics{display:grid;grid-template-columns:.9fr .9fr .75fr 1.65fr;align-items:stretch;gap:0;min-width:0}
.seller-commercial-metrics>div{min-width:0;padding:3px 12px;border-left:1px solid #E2E8F0;display:flex;flex-direction:column;justify-content:center}
.seller-commercial-metrics>div:first-child{border-left:0;padding-left:0}
.seller-commercial-metrics small{font-size:.58rem;font-weight:900;letter-spacing:.035em;color:#64748B;white-space:nowrap}
.seller-commercial-metrics strong{font-size:1.2rem;line-height:1.08;margin-top:6px;color:#0F172A;font-weight:900;white-space:nowrap}
.seller-commercial-neo strong{font-size:1.32rem;color:#0F172A}
.seller-commercial-neo strong span{font-size:.92em;font-weight:900}
@media(max-width:760px){
.block-container{padding-top:.30rem!important;padding-left:.48rem!important;padding-right:.48rem!important}
.st-key-cdt_top_header{padding:10px 11px 7px!important;margin-bottom:2px!important}
.st-key-header_control_strip,.st-key-compact_top_strip{margin-top:1px!important;margin-bottom:3px!important;padding-top:0!important;padding-bottom:1px!important}
.exec-compact-grid{margin-top:5px!important;margin-bottom:7px!important;gap:6px!important;grid-template-columns:1fr 1fr!important}
.exec-performance{grid-column:1/-1!important}
.exec-compact-card{min-height:0!important;height:auto!important;padding:10px 11px!important;border-radius:11px!important}
.exec-compact-title{margin-bottom:7px!important;font-size:.58rem!important}
.exec-performance-values{grid-template-columns:repeat(3,minmax(0,1fr))!important;gap:5px!important}
.exec-performance-values strong,.exec-performance-values .exec-main-value strong{font-size:clamp(1.55rem,7vw,2.1rem)!important;margin-top:5px!important}
.exec-pair-values{grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:6px!important}
.exec-pair-values strong{font-size:clamp(1.35rem,6vw,1.9rem)!important;margin-top:4px!important}
.exec-performance-values small,.exec-pair-values small{font-size:.52rem!important}
}
@media(max-width:560px){
.st-key-cdt_top_header{padding:9px 10px 6px!important;border-radius:16px!important}
.cdt-brandline{margin-bottom:2px!important}.cdt-title{line-height:1!important}.cdt-unit-emphasis{margin-top:3px!important}
.exec-compact-grid{gap:5px!important;margin-top:4px!important}.exec-compact-card{padding:9px 9px!important}.exec-compact-title{margin-bottom:6px!important}
.exec-performance-values strong,.exec-performance-values .exec-main-value strong{font-size:clamp(1.45rem,7.5vw,1.95rem)!important}
.exec-pair-values strong{font-size:clamp(1.25rem,6.5vw,1.7rem)!important}
div[data-testid="stDialog"] [data-testid="stVerticalBlock"]{gap:.42rem!important}
.seller-mobile-primary{margin-top:6px!important;gap:6px!important}.seller-mobile-primary .seller-kpi{padding:9px 9px!important}.seller-groups{margin-top:5px!important}
.seller-commercial-single{padding:10px 9px;margin-top:7px;border-radius:10px}.seller-commercial-title{font-size:.62rem;margin-bottom:7px}
.seller-commercial-metrics{grid-template-columns:.82fr .82fr .68fr 1.68fr}.seller-commercial-metrics>div{padding:2px 7px}.seller-commercial-metrics>div:first-child{padding-left:0}
.seller-commercial-metrics small{font-size:.48rem}.seller-commercial-metrics strong{font-size:.92rem;margin-top:4px}.seller-commercial-neo strong{font-size:1rem;white-space:normal;line-height:1.05}
.seller-group-title.award{margin-top:9px!important;margin-bottom:5px!important}.seller-kpi-grid.award-grid{gap:6px!important}
}
@media(max-width:360px){.seller-commercial-metrics{grid-template-columns:.8fr .8fr .65fr 1.75fr}.seller-commercial-metrics>div{padding:2px 5px}.seller-commercial-metrics small{font-size:.43rem}.seller-commercial-metrics strong{font-size:.84rem}.seller-commercial-neo strong{font-size:.91rem}}
</style>""",unsafe_allow_html=True)
    st.markdown("""<style>
/* Refinamento visual final do topo e KPIs — sem alterar lógica */
.st-key-cdt_top_header{padding-top:18px!important;padding-bottom:14px!important;margin-bottom:0!important}
.st-key-cdt_top_header [data-testid="stVerticalBlock"]{gap:.35rem!important}
.st-key-cdt_top_header .cdt-brandline{margin-bottom:4px!important}
.st-key-cdt_top_header .cdt-title{margin:0!important;line-height:1.02!important}
.st-key-cdt_top_header .cdt-unit-emphasis{margin-top:4px!important;line-height:1!important}
.st-key-header_control_strip{margin-top:4px!important;padding-top:0!important;padding-bottom:4px!important}
.st-key-header_control_strip [data-testid="stHorizontalBlock"]{gap:8px!important;align-items:center!important}
.st-key-header_control_strip [data-testid="stSegmentedControl"]{margin:0!important}
.header-meta{white-space:nowrap!important}
.exec-compact-grid{margin-top:16px!important;gap:18px!important;align-items:stretch!important}
.exec-compact-card{min-height:0!important;height:auto!important;padding:22px 28px!important}
.exec-compact-title{margin-bottom:18px!important}
.exec-performance-values,.exec-pair-values{align-items:end!important}
.exec-performance-values strong,.exec-pair-values strong{font-size:clamp(2.25rem,3.2vw,3.7rem)!important;line-height:.95!important;letter-spacing:-.035em!important}
.exec-main-value strong{font-size:clamp(2.55rem,3.7vw,4.1rem)!important}
.exec-performance-values small,.exec-pair-values small{font-size:clamp(.72rem,.9vw,.95rem)!important;margin-bottom:8px!important}
@media(max-width:900px){
  .st-key-cdt_top_header{padding:14px 16px 10px!important}
  .st-key-header_control_strip{padding:0 2px 4px!important}
  .exec-compact-grid{margin-top:10px!important;gap:10px!important}
  .exec-compact-card{padding:16px 14px!important}
  .exec-compact-title{margin-bottom:12px!important}
  .exec-performance-values strong,.exec-pair-values strong{font-size:clamp(1.65rem,7vw,2.35rem)!important}
  .exec-main-value strong{font-size:clamp(1.85rem,8vw,2.65rem)!important}
}
@media(max-width:600px){
  .st-key-cdt_top_header{padding:12px 12px 8px!important;border-radius:24px!important;position:relative!important}
  .st-key-header_control_strip [data-testid="stHorizontalBlock"]{display:grid!important;grid-template-columns:minmax(0,1fr) minmax(0,1fr)!important;gap:6px 8px!important;align-items:center!important}
  .st-key-header_control_strip [data-testid="column"]:nth-child(1){grid-column:1!important;grid-row:1!important;width:100%!important}
  .st-key-header_control_strip [data-testid="column"]:nth-child(2){grid-column:1!important;grid-row:2!important;width:100%!important}
  .st-key-header_control_strip [data-testid="column"]:nth-child(3){grid-column:2!important;grid-row:2!important;width:100%!important}
  .st-key-cdt_top_header [data-testid="stPopover"]{position:absolute!important;right:12px!important;bottom:44px!important;width:calc(50% - 16px)!important;z-index:5!important}
  .st-key-cdt_top_header [data-testid="stPopover"]>button{width:100%!important;height:36px!important;min-height:36px!important;justify-content:center!important;border-radius:10px!important;font-size:.68rem!important}
  .st-key-header_control_strip [data-testid="stSegmentedControl"] button{height:36px!important;min-height:36px!important}
  .header-meta{font-size:.64rem!important;line-height:1.1!important;padding:1px 0!important}
  .st-key-cdt_top_header .cdt-title{font-size:clamp(1.65rem,8vw,2.2rem)!important}
  .st-key-cdt_top_header .cdt-brandline{font-size:.72rem!important}
  .st-key-cdt_top_header .cdt-unit-emphasis{font-size:clamp(1.2rem,6vw,1.7rem)!important}
  .st-key-header_control_strip [data-testid="stHorizontalBlock"]{gap:4px!important;flex-wrap:wrap!important}
  .header-meta{font-size:.64rem!important}
  .header-meta-icon{font-size:.72rem!important}
  .exec-compact-grid{grid-template-columns:1fr!important;gap:8px!important}
  .exec-performance{grid-column:1!important}
  .exec-goal,.exec-energy{grid-column:auto!important}
  .exec-compact-card{padding:14px 12px!important}
  .exec-compact-title{font-size:.78rem!important;margin-bottom:10px!important}
  .exec-performance-values{grid-template-columns:repeat(3,minmax(0,1fr))!important;gap:6px!important}
  .exec-pair-values{grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:8px!important}
  .exec-performance-values strong,.exec-pair-values strong{font-size:clamp(1.55rem,8vw,2.15rem)!important}
  .exec-main-value strong{font-size:clamp(1.8rem,9vw,2.45rem)!important}
  .exec-performance-values small,.exec-pair-values small{font-size:.62rem!important;margin-bottom:5px!important}
}
</style>""",unsafe_allow_html=True)
    st.markdown("""<style>
/* Correção definitiva do cabeçalho mobile: sem sobreposição e com controles organizados. */
@media(max-width:600px){
  .st-key-cdt_top_header{position:relative!important;overflow:visible!important;}

  /* O menu do usuário volta ao fluxo normal: nunca pode flutuar sobre atualização/semanas. */
  .st-key-cdt_top_header [data-testid="stPopover"]{
    position:static!important;right:auto!important;bottom:auto!important;left:auto!important;top:auto!important;
    width:100%!important;display:flex!important;justify-content:flex-end!important;z-index:auto!important;
  }
  .st-key-cdt_top_header [data-testid="stPopover"]>button{
    width:100%!important;max-width:100%!important;min-width:0!important;height:36px!important;min-height:36px!important;
    padding:0 9px!important;border-radius:10px!important;font-size:.64rem!important;white-space:nowrap!important;
    overflow:hidden!important;text-overflow:ellipsis!important;
  }

  /* Faixa de navegação: grid previsível, sem flex-basis conflitantes. */
  .st-key-header_control_strip{margin-top:10px!important;padding:0!important;width:100%!important;}
  .st-key-header_control_strip > div[data-testid="stHorizontalBlock"]{
    display:grid!important;grid-template-columns:minmax(0,1fr) minmax(0,1fr)!important;
    gap:6px 8px!important;align-items:center!important;width:100%!important;flex-wrap:unset!important;
  }
  .st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]{
    width:100%!important;max-width:none!important;min-width:0!important;flex:none!important;
  }
  .st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(1){grid-column:1 / -1!important;grid-row:1!important;}
  .st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(2){grid-column:1!important;grid-row:2!important;}
  .st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(3){grid-column:2!important;grid-row:2!important;}
  .st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(4){grid-column:1 / -1!important;grid-row:3!important;overflow:hidden!important;}

  /* Visão Geral / Semanal sempre lado a lado. */
  .st-key-top_nav_area [data-testid="stSegmentedControl"]{width:100%!important;min-height:38px!important;}
  .st-key-top_nav_area [data-testid="stSegmentedControl"]>div{
    display:flex!important;flex-direction:row!important;flex-wrap:nowrap!important;width:100%!important;gap:0!important;
  }
  .st-key-top_nav_area [data-testid="stSegmentedControl"] button{
    flex:1 1 50%!important;width:50%!important;min-width:0!important;height:38px!important;min-height:38px!important;
    padding:0 8px!important;font-size:.66rem!important;white-space:nowrap!important;
  }

  /* Atualização e competência permanecem em linha própria, sem ícones e sem invadir outros controles. */
  .header-meta{
    display:block!important;width:100%!important;min-width:0!important;padding:2px 0!important;margin:0!important;
    font-size:.60rem!important;line-height:1.15!important;white-space:normal!important;overflow:visible!important;text-overflow:clip!important;
  }
  .header-month{text-align:right!important;}

  /* Semanas: uma única faixa rolável dentro do componente, nunca sobreposta ao usuário. */
  .st-key-header_control_strip [data-testid="column"]:nth-child(4) [data-testid="stSegmentedControl"]{
    width:100%!important;min-width:0!important;overflow-x:auto!important;overflow-y:hidden!important;
    -webkit-overflow-scrolling:touch!important;scrollbar-width:none!important;
  }
  .st-key-header_control_strip [data-testid="column"]:nth-child(4) [data-testid="stSegmentedControl"]::-webkit-scrollbar{display:none!important;}
  .st-key-header_control_strip [data-testid="column"]:nth-child(4) [data-testid="stSegmentedControl"]>div{
    display:flex!important;flex-direction:row!important;flex-wrap:nowrap!important;width:max-content!important;min-width:100%!important;gap:0!important;
  }
  .st-key-header_control_strip [data-testid="column"]:nth-child(4) [data-testid="stSegmentedControl"] button{
    flex:0 0 auto!important;min-width:54px!important;height:36px!important;min-height:36px!important;padding:0 9px!important;font-size:.62rem!important;
  }
}

@media(max-width:390px){
  .st-key-cdt_top_header [data-testid="stPopover"]>button{font-size:.59rem!important;padding:0 7px!important;}
  .st-key-top_nav_area [data-testid="stSegmentedControl"] button{font-size:.62rem!important;padding:0 5px!important;}
  .header-meta{font-size:.56rem!important;}
  .st-key-header_control_strip [data-testid="column"]:nth-child(4) [data-testid="stSegmentedControl"] button{min-width:50px!important;padding:0 7px!important;font-size:.59rem!important;}
}
</style>""",unsafe_allow_html=True)
    st.markdown("""<style>
/* Correção robusta final dos controles do cabeçalho no mobile. */
@media(max-width:600px){
  .st-key-cdt_top_header{overflow:visible!important;}
  .st-key-cdt_top_header [data-testid="stHorizontalBlock"]{align-items:start!important;}
  .st-key-cdt_top_header [data-testid="stPopover"]{position:static!important;width:100%!important;display:flex!important;justify-content:flex-end!important;}
  .st-key-cdt_top_header [data-testid="stPopover"]>button{width:100%!important;min-width:0!important;max-width:100%!important;height:36px!important;min-height:36px!important;}

  /* Grade estável do bloco inferior do cabeçalho. */
  .st-key-header_control_strip{width:100%!important;margin-top:10px!important;padding:0!important;}
  .st-key-header_control_strip>[data-testid="stVerticalBlock"]{width:100%!important;}
  .st-key-header_control_strip > div[data-testid="stHorizontalBlock"]{
    display:grid!important;grid-template-columns:minmax(0,1fr) minmax(0,1fr)!important;
    gap:6px 8px!important;width:100%!important;align-items:center!important;
  }
  .st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]{width:100%!important;min-width:0!important;max-width:none!important;flex:none!important;}
  .st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(1){grid-column:1 / -1!important;grid-row:1!important;}
  .st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(2){grid-column:1!important;grid-row:2!important;}
  .st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(3){grid-column:2!important;grid-row:2!important;}
  .st-key-header_control_strip > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(4){grid-column:1 / -1!important;grid-row:3!important;width:100%!important;overflow:hidden!important;}

  /* VISÃO GERAL + SEMANAL: força exatamente uma linha. */
  .st-key-top_nav_area [data-testid="stSegmentedControl"]{width:100%!important;min-width:0!important;overflow:hidden!important;}
  .st-key-top_nav_area [data-testid="stSegmentedControl"] div{
    flex-direction:row!important;flex-wrap:nowrap!important;white-space:nowrap!important;min-width:0!important;
  }
  .st-key-top_nav_area [data-testid="stSegmentedControl"]>div,
  .st-key-top_nav_area [data-testid="stSegmentedControl"] [role="radiogroup"],
  .st-key-top_nav_area [data-testid="stSegmentedControl"] [data-baseweb="button-group"]{
    display:flex!important;flex-direction:row!important;flex-wrap:nowrap!important;width:100%!important;gap:0!important;
  }
  .st-key-top_nav_area [data-testid="stSegmentedControl"] button{
    display:flex!important;flex:1 1 0!important;width:auto!important;min-width:0!important;max-width:none!important;
    height:38px!important;min-height:38px!important;padding:0 8px!important;justify-content:center!important;
    white-space:nowrap!important;margin:0!important;
  }

  /* Semanas: S1..S6 sempre em uma única linha, sem quebrar ou sobrepor. */
  .st-key-header_control_strip [data-testid="column"]:nth-child(4) [data-testid="stSegmentedControl"]{
    width:100%!important;min-width:0!important;overflow:hidden!important;
  }
  .st-key-header_control_strip [data-testid="column"]:nth-child(4) [data-testid="stSegmentedControl"] div{
    flex-direction:row!important;flex-wrap:nowrap!important;white-space:nowrap!important;min-width:0!important;
  }
  .st-key-header_control_strip [data-testid="column"]:nth-child(4) [data-testid="stSegmentedControl"]>div,
  .st-key-header_control_strip [data-testid="column"]:nth-child(4) [data-testid="stSegmentedControl"] [role="radiogroup"],
  .st-key-header_control_strip [data-testid="column"]:nth-child(4) [data-testid="stSegmentedControl"] [data-baseweb="button-group"]{
    display:flex!important;flex-direction:row!important;flex-wrap:nowrap!important;width:100%!important;gap:0!important;
  }
  .st-key-header_control_strip [data-testid="column"]:nth-child(4) [data-testid="stSegmentedControl"] button{
    display:flex!important;flex:1 1 0!important;width:auto!important;min-width:0!important;max-width:none!important;
    height:34px!important;min-height:34px!important;padding:0 3px!important;justify-content:center!important;
    font-size:.58rem!important;white-space:nowrap!important;margin:0!important;
  }

  .header-meta{width:100%!important;min-width:0!important;margin:0!important;padding:1px 0!important;font-size:.58rem!important;line-height:1.15!important;white-space:nowrap!important;overflow:hidden!important;text-overflow:ellipsis!important;}
  .header-month{text-align:right!important;}
}

@media(max-width:390px){
  .st-key-top_nav_area [data-testid="stSegmentedControl"] button{font-size:.61rem!important;padding:0 5px!important;}
  .st-key-top_nav_buttons .stButton button p,.st-key-top_nav_buttons .stButton button span{font-size:.59rem!important;letter-spacing:-.015em!important;}
  .st-key-header_control_strip [data-testid="column"]:nth-child(4) [data-testid="stSegmentedControl"] button{font-size:.54rem!important;padding:0 2px!important;}
  .header-meta{font-size:.54rem!important;}
}
</style>""",unsafe_allow_html=True)
    st.markdown("""<style>
/* CORRECAO ESTRUTURAL FINAL DOS CONTROLES MOBILE.
   Substitui a dependencia visual do segmented_control por botoes em grids fixos. */
@media(max-width:600px){
  /* Navegacao principal: três botoes obrigatoriamente lado a lado. */
  .st-key-top_nav_buttons{width:100%!important;min-width:0!important;margin:0!important;padding:0!important;}
  .st-key-top_nav_buttons>[data-testid="stVerticalBlock"]{width:100%!important;gap:0!important;}
  .st-key-top_nav_buttons > div[data-testid="stHorizontalBlock"]{
    display:grid!important;grid-template-columns:repeat(3,minmax(0,1fr))!important;
    gap:0!important;width:100%!important;min-width:0!important;align-items:stretch!important;
  }
  .st-key-header_control_strip .st-key-top_nav_buttons [data-testid="column"]{
    display:block!important;width:100%!important;min-width:0!important;max-width:none!important;
    flex:none!important;margin:0!important;padding:0!important;grid-column:auto!important;grid-row:auto!important;
  }
  .st-key-top_nav_buttons .stButton{width:100%!important;margin:0!important;}
  .st-key-top_nav_buttons .stButton button{
    width:100%!important;min-width:0!important;max-width:none!important;height:38px!important;min-height:38px!important;
    margin:0!important;padding:0 8px!important;border-radius:0!important;font-size:.64rem!important;font-weight:850!important;
    white-space:nowrap!important;justify-content:center!important;box-shadow:none!important;
  }
  .st-key-top_nav_buttons .stButton button p,
  .st-key-top_nav_buttons .stButton button span{
    max-width:100%!important;margin:0!important;font-size:.64rem!important;line-height:1!important;
    white-space:nowrap!important;overflow:visible!important;text-overflow:clip!important;letter-spacing:-.01em!important;
  }
  .st-key-top_nav_buttons [data-testid="column"]:first-child .stButton button{border-radius:9px 0 0 9px!important;}
  .st-key-top_nav_buttons [data-testid="column"]:last-child .stButton button{border-radius:0 9px 9px 0!important;}

  /* Seletor semanal: seis (ou quantas existirem) celulas numa unica linha. */
  .st-key-week_nav_buttons{width:100%!important;min-width:0!important;margin:0!important;padding:0!important;overflow:hidden!important;}
  .st-key-week_nav_buttons>[data-testid="stVerticalBlock"]{width:100%!important;gap:0!important;}
  .st-key-week_nav_buttons > div[data-testid="stHorizontalBlock"]{
    display:grid!important;grid-auto-flow:column!important;grid-auto-columns:minmax(44px,1fr)!important;
    gap:0!important;width:100%!important;min-width:0!important;overflow-x:auto!important;overflow-y:hidden!important;
    scrollbar-width:none!important;align-items:stretch!important;
  }
  .st-key-week_nav_buttons > div[data-testid="stHorizontalBlock"]::-webkit-scrollbar{display:none!important;}
  .st-key-header_control_strip .st-key-week_nav_buttons [data-testid="column"]{
    display:block!important;width:100%!important;min-width:44px!important;max-width:none!important;
    flex:none!important;margin:0!important;padding:0!important;grid-column:auto!important;grid-row:auto!important;
  }
  .st-key-week_nav_buttons .stButton{width:100%!important;margin:0!important;}
  .st-key-week_nav_buttons .stButton button{
    width:100%!important;min-width:44px!important;max-width:none!important;height:34px!important;min-height:34px!important;
    margin:0!important;padding:0 4px!important;border-radius:0!important;font-size:.56rem!important;font-weight:850!important;
    white-space:nowrap!important;justify-content:center!important;box-shadow:none!important;
  }
  .st-key-week_nav_buttons .stButton button p,
  .st-key-week_nav_buttons .stButton button span{
    max-width:100%!important;margin:0!important;font-size:.56rem!important;line-height:1!important;
    white-space:nowrap!important;overflow:visible!important;text-overflow:clip!important;
  }
  .st-key-week_nav_buttons [data-testid="column"]:first-child .stButton button{border-radius:8px 0 0 8px!important;}
  .st-key-week_nav_buttons [data-testid="column"]:last-child .stButton button{border-radius:0 8px 8px 0!important;}

  /* O container externo continua a organizar navegacao / meta / semanas sem sobreposicao. */
  .st-key-header_control_strip > div[data-testid="stHorizontalBlock"]{
    display:grid!important;grid-template-columns:minmax(0,1fr) minmax(0,1fr)!important;
    gap:6px 8px!important;width:100%!important;align-items:center!important;
  }
  .st-key-header_control_strip>[data-testid="stVerticalBlock"]{width:100%!important;}
  .st-key-header_control_strip>[data-testid="stVerticalBlock"]>[data-testid="stHorizontalBlock"]>[data-testid="column"]{
    width:100%!important;min-width:0!important;max-width:none!important;flex:none!important;
  }
  .st-key-header_control_strip>[data-testid="stVerticalBlock"]>[data-testid="stHorizontalBlock"]>[data-testid="column"]:nth-child(1){grid-column:1/-1!important;grid-row:1!important;}
  .st-key-header_control_strip>[data-testid="stVerticalBlock"]>[data-testid="stHorizontalBlock"]>[data-testid="column"]:nth-child(2){grid-column:1!important;grid-row:2!important;}
  .st-key-header_control_strip>[data-testid="stVerticalBlock"]>[data-testid="stHorizontalBlock"]>[data-testid="column"]:nth-child(3){grid-column:2!important;grid-row:2!important;}
  .st-key-header_control_strip>[data-testid="stVerticalBlock"]>[data-testid="stHorizontalBlock"]>[data-testid="column"]:nth-child(4){grid-column:1/-1!important;grid-row:3!important;overflow:hidden!important;}
  .header-meta{margin:0!important;padding:1px 0!important;white-space:nowrap!important;overflow:hidden!important;text-overflow:ellipsis!important;}
}
@media(max-width:360px){
  .st-key-top_nav_buttons .stButton button{font-size:.60rem!important;padding:0 5px!important;}
  .st-key-week_nav_buttons .stButton button{font-size:.52rem!important;min-width:42px!important;padding:0 2px!important;}
  .st-key-header_control_strip .st-key-week_nav_buttons [data-testid="column"]{min-width:42px!important;}
}
</style>""",unsafe_allow_html=True)
    st.markdown("""<style>
/* MOBILE NAV BUTTON CLIP FIX — somente mobile; desktop intocado. */
@media(max-width:600px){
  /* O componente principal ocupa exatamente a largura da coluna real. */
  .st-key-top_nav_buttons{width:100%!important;min-width:0!important;max-width:100%!important;box-sizing:border-box!important;overflow:visible!important;}
  .st-key-top_nav_buttons > div[data-testid="stHorizontalBlock"]{
    display:grid!important;grid-template-columns:minmax(0,1fr) minmax(0,1fr)!important;
    gap:6px!important;width:100%!important;min-width:0!important;max-width:100%!important;box-sizing:border-box!important;
  }
  .st-key-top_nav_buttons > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]{
    width:100%!important;min-width:0!important;max-width:100%!important;margin:0!important;padding:0!important;box-sizing:border-box!important;
  }
  .st-key-top_nav_buttons .stButton{width:100%!important;min-width:0!important;max-width:100%!important;margin:0!important;box-sizing:border-box!important;}
  .st-key-top_nav_buttons .stButton button{
    width:100%!important;min-width:0!important;max-width:100%!important;box-sizing:border-box!important;
    white-space:nowrap!important;overflow:hidden!important;text-overflow:clip!important;padding-left:4px!important;padding-right:4px!important;
  }

  /* Semanas permanecem no mesmo visual, apenas sem quebra/corte. */
  .st-key-week_nav_buttons{width:100%!important;min-width:0!important;max-width:100%!important;overflow-x:auto!important;overflow-y:hidden!important;box-sizing:border-box!important;scrollbar-width:none!important;}
  .st-key-week_nav_buttons::-webkit-scrollbar{display:none!important;}
  .st-key-week_nav_buttons > div[data-testid="stHorizontalBlock"]{
    display:flex!important;flex-direction:row!important;flex-wrap:nowrap!important;gap:3px!important;
    width:max-content!important;min-width:100%!important;max-width:none!important;box-sizing:border-box!important;
  }
  .st-key-week_nav_buttons > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]{
    flex:1 0 44px!important;width:auto!important;min-width:44px!important;max-width:none!important;margin:0!important;padding:0!important;box-sizing:border-box!important;
  }
  .st-key-week_nav_buttons .stButton{width:100%!important;min-width:0!important;margin:0!important;}
  .st-key-week_nav_buttons .stButton button{width:100%!important;min-width:0!important;box-sizing:border-box!important;white-space:nowrap!important;overflow:hidden!important;text-overflow:clip!important;}
}
</style>""",unsafe_allow_html=True)
    st.markdown("""<style>
/* AJUSTE FINAL: somente mobile, sem alterar desktop ou a estrutura das colunas. */
@media(max-width:600px){
  .st-key-top_nav_buttons .stButton button{
    box-sizing:border-box!important;
    width:100%!important;min-width:0!important;max-width:100%!important;
    padding-left:3px!important;padding-right:3px!important;
    font-size:clamp(.48rem,2.2vw,.56rem)!important;
    letter-spacing:-.01em!important;line-height:1!important;
    white-space:nowrap!important;overflow:hidden!important;text-overflow:clip!important;
  }
  .st-key-top_nav_buttons .stButton button p,
  .st-key-top_nav_buttons .stButton button span{
    margin:0!important;padding:0!important;max-width:100%!important;
    font:inherit!important;line-height:1!important;letter-spacing:inherit!important;
    white-space:nowrap!important;overflow:hidden!important;text-overflow:clip!important;
  }
  .st-key-week_nav_buttons .stButton button{
    box-sizing:border-box!important;
    padding-left:2px!important;padding-right:2px!important;
    font-size:clamp(.45rem,2vw,.53rem)!important;
    line-height:1!important;white-space:nowrap!important;overflow:hidden!important;text-overflow:clip!important;
  }
  .st-key-week_nav_buttons .stButton button p,
  .st-key-week_nav_buttons .stButton button span{
    margin:0!important;padding:0!important;max-width:100%!important;
    font:inherit!important;line-height:1!important;white-space:nowrap!important;overflow:hidden!important;text-overflow:clip!important;
  }
}
</style>""",unsafe_allow_html=True)

    st.markdown("""<style>
/* Navegação externa ao cabeçalho + ranking semanal em duas colunas. UI apenas. */
.st-key-dashboard_view_controls{
  margin:2px 0 5px!important;padding:0!important;width:100%!important;
}
.st-key-dashboard_view_controls [data-testid="stHorizontalBlock"]{align-items:center!important;gap:6px!important}
.st-key-dashboard_view_controls [data-testid="column"]{min-width:0!important}
.st-key-dashboard_view_controls .header-meta{font-size:.58rem!important;line-height:1.05!important;color:#64748B!important;font-weight:750!important;white-space:nowrap!important;margin:0!important;padding:0!important}
.st-key-dashboard_view_controls .header-month{font-weight:900!important;color:#334155!important;text-align:left!important}

/* Visão Geral / Semanal: seletor pequeno, sem aparência de card. */
.st-key-dashboard_view_controls .st-key-top_nav_buttons{margin:0!important;padding:0!important}
.st-key-dashboard_view_controls .st-key-top_nav_buttons [data-testid="stHorizontalBlock"]{gap:3px!important}
.st-key-dashboard_view_controls .st-key-top_nav_buttons .stButton button{
  min-height:27px!important;height:27px!important;padding:0 7px!important;border-radius:6px!important;
  background:transparent!important;color:#64748B!important;border:1px solid transparent!important;
  box-shadow:none!important;font-size:.57rem!important;font-weight:800!important;white-space:nowrap!important;
}
.st-key-dashboard_view_controls .st-key-top_nav_buttons .stButton button:hover{background:#F8FAFC!important;color:#0F172A!important}
.st-key-dashboard_view_controls .st-key-top_nav_buttons .stButton button[kind="primary"],
.st-key-dashboard_view_controls .st-key-top_nav_buttons [data-testid="stBaseButton-primary"]{
  background:#F8FAFC!important;color:#075B35!important;border-color:#DDE7E2!important;font-weight:950!important;
}

/* Semanas: somente em Semanal, extremamente compactas e neutras. */
.st-key-dashboard_view_controls .st-key-week_nav_buttons{margin:1px 0 0!important;padding:0!important;width:100%!important;max-width:620px!important}
.st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="stHorizontalBlock"]{gap:2px!important;align-items:center!important}
.st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button{
  min-height:24px!important;height:24px!important;padding:0 5px!important;border-radius:4px!important;
  background:transparent!important;color:#64748B!important;border:0!important;border-bottom:1px solid transparent!important;
  box-shadow:none!important;font-size:.53rem!important;font-weight:750!important;white-space:nowrap!important;
}
.st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button:hover{background:#F8FAFC!important;color:#0F172A!important}
.st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button[kind="primary"],
.st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="stBaseButton-primary"]{
  color:#0F172A!important;font-weight:950!important;border-bottom:2px solid #075B35!important;background:transparent!important;
}

/* Ranking semanal: 1º|2º, 3º|4º... no desktop, sem mudar ordem ou dados. */
@media(min-width:701px){
  .weekly-game-list{display:grid!important;grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:8px 10px!important;margin:7px 0 12px!important;align-items:stretch!important}
  .weekly-game-card{height:100%!important;min-width:0!important;padding:9px 10px!important;border-radius:10px!important}
  .weekly-game-head{grid-template-columns:30px minmax(0,1fr) auto!important;gap:6px!important}
  .weekly-game-head b{font-size:.74rem!important}
  .weekly-pos{font-size:.68rem!important}
  .weekly-money-emoji{font-size:.90rem!important}
  .weekly-game-main{gap:6px!important;margin-top:5px!important}
  .weekly-game-main>div{padding:5px 7px!important;min-width:0!important}
  .weekly-game-main strong{font-size:1.15rem!important}
  .weekly-prize strong{font-size:.96rem!important}
  .weekly-game-main small{font-size:.48rem!important}
  .weekly-target{margin-top:5px!important;padding:4px 7px!important;font-size:.59rem!important;line-height:1.15!important}
}

/* Mobile continua em uma coluna e controles nunca se sobrepõem. */
@media(max-width:700px){
  .weekly-game-list{grid-template-columns:1fr!important}
  .st-key-dashboard_view_controls{margin:2px 0 4px!important}
  .st-key-dashboard_view_controls > div[data-testid="stHorizontalBlock"],
  .st-key-dashboard_view_controls > [data-testid="stVerticalBlock"] > div[data-testid="stHorizontalBlock"]{
    display:grid!important;grid-template-columns:minmax(0,1fr) minmax(0,1fr)!important;gap:3px 6px!important;width:100%!important;
  }
  .st-key-dashboard_view_controls > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(1),
  .st-key-dashboard_view_controls > [data-testid="stVerticalBlock"] > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(1){grid-column:1/-1!important;grid-row:1!important}
  .st-key-dashboard_view_controls > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(2),
  .st-key-dashboard_view_controls > [data-testid="stVerticalBlock"] > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(2){grid-column:1!important;grid-row:2!important}
  .st-key-dashboard_view_controls > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(3),
  .st-key-dashboard_view_controls > [data-testid="stVerticalBlock"] > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(3){grid-column:2!important;grid-row:2!important}
  .st-key-dashboard_view_controls > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(4),
  .st-key-dashboard_view_controls > [data-testid="stVerticalBlock"] > div[data-testid="stHorizontalBlock"] > div[data-testid="column"]:nth-child(4){display:none!important}
  .st-key-dashboard_view_controls .st-key-top_nav_buttons .stButton button{height:26px!important;min-height:26px!important;font-size:.56rem!important;padding:0 5px!important}
  .st-key-dashboard_view_controls .header-meta{font-size:.52rem!important}
  .st-key-dashboard_view_controls .st-key-week_nav_buttons{max-width:100%!important;overflow-x:auto!important;overflow-y:hidden!important;scrollbar-width:none!important}
  .st-key-dashboard_view_controls .st-key-week_nav_buttons::-webkit-scrollbar{display:none!important}
  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="stHorizontalBlock"]{display:flex!important;flex-wrap:nowrap!important;width:max-content!important;min-width:100%!important;gap:1px!important}
  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="column"]{flex:1 0 42px!important;min-width:42px!important;width:auto!important}
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button{height:23px!important;min-height:23px!important;padding:0 3px!important;font-size:.50rem!important}
}
</style>""",unsafe_allow_html=True)

    st.markdown("""<style>
/* Ajuste MOBILE: remover espaço vazio superior e fazer todas as semanas caberem sem rolagem. Desktop intocado. */
@media(max-width:700px){
  /* Elimina a faixa vazia criada pelo espaçamento superior padrão do Streamlit no mobile. */
  [data-testid="stAppViewContainer"] > .main,
  [data-testid="stAppViewContainer"] section.main,
  [data-testid="stMain"],
  .stMain{
    padding-top:0!important;
    margin-top:0!important;
  }
  [data-testid="stMainBlockContainer"],
  .main .block-container,
  .block-container{
    padding-top:.35rem!important;
    margin-top:0!important;
  }
  .st-key-cdt_top_header{
    margin-top:0!important;
  }

  /* Seletor de semanas: todas as semanas cabem na largura disponível, sem scroll horizontal. */
  .st-key-dashboard_view_controls .st-key-week_nav_buttons{
    width:100%!important;
    max-width:100%!important;
    min-width:0!important;
    overflow:visible!important;
    margin:1px 0 0!important;
    padding:0!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="stHorizontalBlock"]{
    display:flex!important;
    flex-direction:row!important;
    flex-wrap:nowrap!important;
    width:100%!important;
    min-width:0!important;
    max-width:100%!important;
    gap:2px!important;
    overflow:visible!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="column"]{
    flex:1 1 0!important;
    width:auto!important;
    min-width:0!important;
    max-width:none!important;
    padding:0!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton,
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton>div{
    width:100%!important;
    min-width:0!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button{
    width:100%!important;
    min-width:0!important;
    max-width:100%!important;
    height:22px!important;
    min-height:22px!important;
    padding:0 1px!important;
    border-radius:4px!important;
    font-size:clamp(.43rem,1.9vw,.50rem)!important;
    line-height:1!important;
    white-space:nowrap!important;
    overflow:hidden!important;
    text-overflow:clip!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button p,
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button span{
    margin:0!important;
    padding:0!important;
    white-space:nowrap!important;
    font:inherit!important;
    line-height:1!important;
  }
}
@media(max-width:390px){
  [data-testid="stMainBlockContainer"],.main .block-container,.block-container{padding-top:.22rem!important;}
  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="stHorizontalBlock"]{gap:1px!important;}
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button{
    height:21px!important;min-height:21px!important;font-size:clamp(.40rem,1.8vw,.47rem)!important;
  }
}
</style>""",unsafe_allow_html=True)

    st.markdown("""<style>
/* CORREÇÃO FINAL DO SELETOR DE SEMANAS MOBILE - 2026-08-24 */
@media(max-width:700px){
  .st-key-dashboard_view_controls .st-key-week_nav_buttons{
    width:100%!important;max-width:100%!important;min-width:0!important;
    overflow:hidden!important;box-sizing:border-box!important;margin:1px 0 0!important;padding:0!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons > [data-testid="stVerticalBlock"]{
    width:100%!important;max-width:100%!important;min-width:0!important;overflow:hidden!important;box-sizing:border-box!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="stHorizontalBlock"]{
    display:flex!important;flex-direction:row!important;flex-wrap:nowrap!important;
    width:100%!important;max-width:100%!important;min-width:0!important;
    gap:1px!important;justify-content:flex-start!important;overflow:hidden!important;box-sizing:border-box!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="column"]{
    flex:0 0 26px!important;width:26px!important;min-width:26px!important;max-width:26px!important;
    margin:0!important;padding:0!important;box-sizing:border-box!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton,
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton>div{
    width:26px!important;min-width:26px!important;max-width:26px!important;margin:0!important;padding:0!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button{
    width:26px!important;min-width:26px!important;max-width:26px!important;
    height:25px!important;min-height:25px!important;max-height:25px!important;
    margin:0!important;padding:0 1px!important;border-radius:4px!important;
    font-size:.52rem!important;line-height:1!important;white-space:nowrap!important;overflow:hidden!important;text-overflow:clip!important;
    box-sizing:border-box!important;justify-content:center!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button p,
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button span{
    margin:0!important;padding:0!important;font:inherit!important;line-height:1!important;white-space:nowrap!important;
  }
}
@media(max-width:390px){
  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="column"],
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton,
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton>div,
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button{
    width:24px!important;min-width:24px!important;max-width:24px!important;flex-basis:24px!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button{height:24px!important;min-height:24px!important;max-height:24px!important;font-size:.49rem!important;}
}
</style>""",unsafe_allow_html=True)

    st.markdown("""<style>
/* Correção final do espaço vazio superior do Streamlit.
   Não altera componentes, dados ou regras; apenas remove o espaçamento estrutural antes do painel. */
[data-testid="stAppViewContainer"],
[data-testid="stAppViewContainer"] > .main,
[data-testid="stAppViewContainer"] section.main,
[data-testid="stMain"],
.stMain{
  margin-top:0!important;
  padding-top:0!important;
}

/* O header nativo do Streamlit estava reservando altura mesmo sem conteúdo útil. */
[data-testid="stHeader"]{
  height:0!important;
  min-height:0!important;
  max-height:0!important;
  margin:0!important;
  padding:0!important;
  background:transparent!important;
}
[data-testid="stHeader"] > div{
  height:0!important;
  min-height:0!important;
  margin:0!important;
  padding:0!important;
}

/* Garante que o primeiro conteúdo real comece imediatamente no topo útil da aplicação. */
[data-testid="stMainBlockContainer"],
section.main > div.block-container,
.main .block-container,
.block-container{
  padding-top:.65rem!important;
  margin-top:0!important;
}
.st-key-cdt_top_header{
  margin-top:0!important;
}

@media(max-width:700px){
  [data-testid="stMainBlockContainer"],
  section.main > div.block-container,
  .main .block-container,
  .block-container{
    padding-top:.22rem!important;
    margin-top:0!important;
  }
}


/* CORREÇÃO VISIBILIDADE DO SELETOR SEMANAL MOBILE - 2026-08 */
@media(max-width:700px){
  .st-key-dashboard_view_controls .st-key-week_nav_buttons{
    width:100%!important;
    max-width:100%!important;
    min-width:0!important;
    overflow-x:auto!important;
    overflow-y:hidden!important;
    box-sizing:border-box!important;
    -webkit-overflow-scrolling:touch!important;
    scrollbar-width:none!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons::-webkit-scrollbar{display:none!important;}
  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="stHorizontalBlock"]{
    display:flex!important;
    flex-direction:row!important;
    flex-wrap:nowrap!important;
    justify-content:flex-start!important;
    align-items:center!important;
    width:auto!important;
    min-width:0!important;
    max-width:none!important;
    gap:1px!important;
    overflow:visible!important;
    box-sizing:border-box!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="column"]{
    flex:0 0 26px!important;
    width:26px!important;
    min-width:26px!important;
    max-width:26px!important;
    padding:0!important;
    margin:0!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton,
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton>div{
    width:26px!important;
    min-width:26px!important;
    max-width:26px!important;
    margin:0!important;
    padding:0!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button{
    width:26px!important;
    min-width:26px!important;
    max-width:26px!important;
    height:25px!important;
    min-height:25px!important;
    padding:0 1px!important;
    margin:0!important;
    font-size:.50rem!important;
    line-height:1!important;
    box-sizing:border-box!important;
  }
}


/* CORREÇÃO VISIBILIDADE DO SELETOR SEMANAL MOBILE - 2026-08 */
@media(max-width:700px){
  .st-key-dashboard_view_controls .st-key-week_nav_buttons{
    width:100%!important;
    max-width:100%!important;
    min-width:0!important;
    overflow-x:auto!important;
    overflow-y:hidden!important;
    box-sizing:border-box!important;
    -webkit-overflow-scrolling:touch!important;
    scrollbar-width:none!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons::-webkit-scrollbar{display:none!important;}
  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="stHorizontalBlock"]{
    display:flex!important;
    flex-direction:row!important;
    flex-wrap:nowrap!important;
    justify-content:flex-start!important;
    align-items:center!important;
    width:auto!important;
    min-width:0!important;
    max-width:none!important;
    gap:1px!important;
    overflow:visible!important;
    box-sizing:border-box!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="column"]{
    flex:0 0 26px!important;
    width:26px!important;
    min-width:26px!important;
    max-width:26px!important;
    padding:0!important;
    margin:0!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton,
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton>div{
    width:26px!important;
    min-width:26px!important;
    max-width:26px!important;
    margin:0!important;
    padding:0!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button{
    width:26px!important;
    min-width:26px!important;
    max-width:26px!important;
    height:25px!important;
    min-height:25px!important;
    padding:0 1px!important;
    margin:0!important;
    font-size:.50rem!important;
    line-height:1!important;
    box-sizing:border-box!important;
  }
}

/* POPUP EXECUTIVO DO VENDEDOR - 2026-08 */
.seller-executive-popup{display:flex;flex-direction:column;gap:10px;margin-top:2px}
.seller-result-card{background:linear-gradient(120deg,#0F172A,#172554);color:#fff;border-radius:14px;padding:14px 16px;box-shadow:0 4px 16px rgba(15,23,42,.12)}
.seller-result-title,.seller-commercial-title{font-size:.66rem;font-weight:900;letter-spacing:.075em;text-transform:uppercase}
.seller-result-title{color:#E2E8F0;margin-bottom:10px}
.seller-result-main{display:grid;grid-template-columns:1.15fr 1fr 1fr;gap:8px}
.seller-result-kpi{min-width:0;border-left:1px solid rgba(255,255,255,.20);padding:2px 12px}
.seller-result-kpi:first-child{border-left:0;padding-left:0}
.seller-result-kpi small,.seller-result-secondary small{display:block;color:#CBD5E1;font-size:.58rem;font-weight:850;letter-spacing:.045em}
.seller-result-kpi strong{display:block;color:#fff;font-size:1.7rem;line-height:1.05;margin-top:5px;font-weight:950;white-space:nowrap}
.seller-result-kpi.hero strong{font-size:2.05rem}
.seller-result-secondary{display:grid;grid-template-columns:1fr 1fr;gap:8px;margin-top:10px;padding-top:9px;border-top:1px solid rgba(255,255,255,.15)}
.seller-result-secondary>div{display:flex;align-items:baseline;gap:8px}
.seller-result-secondary strong{font-size:1.05rem;color:#fff}
.seller-commercial-refined{margin:0!important}
.seller-commercial-refined .seller-commercial-metrics{grid-template-columns:1fr .8fr 1.55fr!important}
.seller-finance-primary{display:grid;grid-template-columns:1fr 1fr;gap:10px}
.seller-finance-primary .seller-kpi{min-height:112px}
.seller-finance-primary .seller-kpi strong{font-size:1.55rem}
.seller-finance-detail{display:grid;grid-template-columns:repeat(4,minmax(0,1fr));gap:8px}
.seller-finance-detail .seller-kpi{min-height:88px;padding:11px 12px}
.seller-finance-detail .seller-kpi strong{font-size:1.05rem}

@media(max-width:560px){
  [data-testid="stDialog"] .seller-executive-popup{gap:6px!important}
  [data-testid="stDialog"] .seller-result-card{padding:9px 10px!important;border-radius:10px!important}
  [data-testid="stDialog"] .seller-result-title{font-size:.52rem!important;margin-bottom:6px!important}
  [data-testid="stDialog"] .seller-result-main{grid-template-columns:repeat(3,minmax(0,1fr))!important;gap:3px!important}
  [data-testid="stDialog"] .seller-result-kpi{padding:1px 6px!important}
  [data-testid="stDialog"] .seller-result-kpi:first-child{padding-left:0!important}
  [data-testid="stDialog"] .seller-result-kpi small,[data-testid="stDialog"] .seller-result-secondary small{font-size:.43rem!important}
  [data-testid="stDialog"] .seller-result-kpi strong{font-size:1.02rem!important;margin-top:3px!important;white-space:normal!important}
  [data-testid="stDialog"] .seller-result-kpi.hero strong{font-size:1.2rem!important}
  [data-testid="stDialog"] .seller-result-secondary{margin-top:6px!important;padding-top:5px!important;gap:4px!important}
  [data-testid="stDialog"] .seller-result-secondary>div{gap:4px!important}
  [data-testid="stDialog"] .seller-result-secondary strong{font-size:.8rem!important}
  [data-testid="stDialog"] .seller-commercial-refined{padding:8px!important}
  [data-testid="stDialog"] .seller-commercial-refined .seller-commercial-title{font-size:.5rem!important;margin-bottom:5px!important}
  [data-testid="stDialog"] .seller-commercial-refined .seller-commercial-metrics{grid-template-columns:.8fr .65fr 1.55fr!important;gap:0!important}
  [data-testid="stDialog"] .seller-commercial-refined .seller-commercial-metrics>div{padding:2px 6px!important}
  [data-testid="stDialog"] .seller-commercial-refined small{font-size:.42rem!important}
  [data-testid="stDialog"] .seller-commercial-refined strong{font-size:.82rem!important;white-space:normal!important}
  [data-testid="stDialog"] .seller-commercial-refined .seller-commercial-neo strong{font-size:.78rem!important}
  [data-testid="stDialog"] .seller-group-title.award{font-size:.52rem!important;margin:2px 0 3px!important}
  [data-testid="stDialog"] .seller-finance-primary{grid-template-columns:1fr 1fr!important;gap:5px!important}
  [data-testid="stDialog"] .seller-finance-primary .seller-kpi{min-height:66px!important;padding:7px!important}
  [data-testid="stDialog"] .seller-finance-primary .seller-kpi strong{font-size:.98rem!important}
  [data-testid="stDialog"] .seller-finance-detail{grid-template-columns:repeat(2,minmax(0,1fr))!important;gap:4px!important}
  [data-testid="stDialog"] .seller-finance-detail .seller-kpi{min-height:50px!important;padding:6px!important}
  [data-testid="stDialog"] .seller-finance-detail .seller-kpi strong{font-size:.76rem!important}
  [data-testid="stDialog"] .seller-finance-detail .seller-kpi small{font-size:.4rem!important}
  [data-testid="stDialog"] .seller-finance-detail .seller-kpi span{font-size:.4rem!important;margin-top:2px!important}
}


/* CORRECAO ESTRUTURAL DO ESPACO SUPERIOR - 2026-08 */
html,body{margin:0!important;padding:0!important}
[data-testid="stAppViewContainer"]{margin-top:0!important;padding-top:0!important}
[data-testid="stAppViewContainer"]>.main{margin-top:0!important;padding-top:0!important}
[data-testid="stAppViewBlockContainer"]{margin-top:0!important;padding-top:.35rem!important}
section.main>div{margin-top:0!important;padding-top:.35rem!important}
.block-container{margin-top:0!important;padding-top:.35rem!important}
@media(max-width:900px){
  [data-testid="stAppViewContainer"],
  [data-testid="stAppViewContainer"]>.main,
  [data-testid="stAppViewBlockContainer"],
  section.main>div,
  .block-container{margin-top:0!important;padding-top:.18rem!important}
}


/* POPUP COMO EXTENSAO DO RANKING - 2026-08 */
.seller-ranking-popup{background:var(--seller-performance,#0891B2);border-radius:14px;padding:12px;color:#fff;box-shadow:0 4px 14px rgba(15,23,42,.12);margin:4px 0 8px;overflow:hidden}
.seller-ranking-strip{display:grid;grid-template-columns:minmax(0,1fr) 92px;gap:8px;align-items:stretch}
.seller-ranking-metrics{display:grid;grid-template-columns:repeat(7,minmax(0,1fr));min-width:0}
.seller-rank-metric{min-width:0;text-align:center;padding:8px 7px;border-left:1px solid rgba(255,255,255,.22);display:flex;flex-direction:column;justify-content:center}
.seller-rank-metric:first-child{border-left:0}
.seller-rank-metric strong,.seller-rank-award strong{display:block;color:#fff;font-size:1.18rem;font-weight:950;line-height:1.05;white-space:nowrap}
.seller-rank-metric.main strong{font-size:1.35rem}
.seller-rank-metric small,.seller-rank-award small{display:block;color:rgba(255,255,255,.88);font-size:.48rem;font-weight:900;line-height:1.15;margin-top:5px;letter-spacing:.02em}
.seller-rank-metric.neo{background:rgba(255,255,255,.12);margin:2px;border-radius:8px;border-left:0}
.seller-ranking-emoji{display:flex;align-items:center;justify-content:center;background:rgba(255,255,255,.14);border-radius:9px;font-size:2rem;min-width:0}
.seller-ranking-awards{display:grid;grid-template-columns:repeat(6,minmax(0,1fr));margin-top:7px;background:rgba(3,19,45,.16);border-radius:9px;overflow:hidden}
.seller-rank-award{min-width:0;text-align:center;padding:9px 7px;border-left:1px solid rgba(255,255,255,.18)}
.seller-rank-award:first-child{border-left:0}
.seller-rank-award strong{font-size:1rem}
.seller-rank-award.main,.seller-rank-award.total{background:rgba(3,19,45,.26)}
.seller-rank-award.total strong{font-size:1.12rem}

@media(max-width:700px){
  [data-testid="stDialog"] .seller-ranking-popup{padding:7px;border-radius:10px;margin:2px 0 5px}
  [data-testid="stDialog"] .seller-ranking-strip{grid-template-columns:minmax(0,1fr) 54px;gap:5px}
  [data-testid="stDialog"] .seller-ranking-metrics{grid-template-columns:repeat(4,minmax(0,1fr));gap:0}
  [data-testid="stDialog"] .seller-rank-metric{padding:6px 3px;border-bottom:1px solid rgba(255,255,255,.14)}
  [data-testid="stDialog"] .seller-rank-metric:nth-child(5){border-left:0}
  [data-testid="stDialog"] .seller-rank-metric strong{font-size:.82rem;white-space:normal}
  [data-testid="stDialog"] .seller-rank-metric.main strong{font-size:.94rem}
  [data-testid="stDialog"] .seller-rank-metric small{font-size:.38rem;margin-top:3px}
  [data-testid="stDialog"] .seller-ranking-emoji{font-size:1.45rem}
  [data-testid="stDialog"] .seller-ranking-awards{grid-template-columns:repeat(3,minmax(0,1fr));margin-top:5px}
  [data-testid="stDialog"] .seller-rank-award{padding:6px 4px;border-bottom:1px solid rgba(255,255,255,.14)}
  [data-testid="stDialog"] .seller-rank-award:nth-child(4){border-left:0}
  [data-testid="stDialog"] .seller-rank-award strong{font-size:.72rem;white-space:normal}
  [data-testid="stDialog"] .seller-rank-award.total strong{font-size:.78rem}
  [data-testid="stDialog"] .seller-rank-award small{font-size:.36rem;margin-top:3px}
}

</style>""",unsafe_allow_html=True)
    st.markdown("""<style>
/* SELETOR SEMANAL MOBILE ULTRACOMPACTO - 2026-08-24 */
@media(max-width:700px){
  .st-key-week_nav_buttons{
    width:100%!important;
    min-width:0!important;
    max-width:100%!important;
    margin:0!important;
    padding:0!important;
    overflow-x:auto!important;
    overflow-y:hidden!important;
    scrollbar-width:none!important;
    -webkit-overflow-scrolling:touch!important;
  }
  .st-key-week_nav_buttons::-webkit-scrollbar{display:none!important}
  .st-key-week_nav_buttons>[data-testid="stVerticalBlock"]{gap:0!important;width:auto!important;min-width:0!important}
  .st-key-week_nav_buttons>div[data-testid="stHorizontalBlock"],
  .st-key-week_nav_buttons>[data-testid="stVerticalBlock"]>div[data-testid="stHorizontalBlock"]{
    display:flex!important;
    flex-direction:row!important;
    flex-wrap:nowrap!important;
    justify-content:flex-start!important;
    align-items:center!important;
    gap:2px!important;
    width:max-content!important;
    min-width:0!important;
    max-width:none!important;
    margin:0!important;
    padding:0!important;
  }
  .st-key-week_nav_buttons [data-testid="column"]{
    flex:0 0 31px!important;
    width:31px!important;
    min-width:31px!important;
    max-width:31px!important;
    margin:0!important;
    padding:0!important;
  }
  .st-key-week_nav_buttons .stButton,
  .st-key-week_nav_buttons .stButton>div{
    width:31px!important;
    min-width:31px!important;
    max-width:31px!important;
    margin:0!important;
    padding:0!important;
  }
  .st-key-week_nav_buttons .stButton button{
    width:31px!important;
    min-width:31px!important;
    max-width:31px!important;
    height:28px!important;
    min-height:28px!important;
    margin:0!important;
    padding:0 2px!important;
    border-radius:6px!important;
    font-size:.60rem!important;
    line-height:1!important;
    white-space:nowrap!important;
    overflow:hidden!important;
    box-sizing:border-box!important;
  }
  /* No mobile exibimos somente S1..S6, sem símbolos de semana atual/concluída. */
  .st-key-week_nav_buttons .stButton button p,
  .st-key-week_nav_buttons .stButton button span{
    font-size:0!important;
    line-height:0!important;
    margin:0!important;
    padding:0!important;
  }
  .st-key-week_nav_buttons [data-testid="column"]:nth-child(1) button:after{content:"S1";font-size:.60rem!important;line-height:1!important}
  .st-key-week_nav_buttons [data-testid="column"]:nth-child(2) button:after{content:"S2";font-size:.60rem!important;line-height:1!important}
  .st-key-week_nav_buttons [data-testid="column"]:nth-child(3) button:after{content:"S3";font-size:.60rem!important;line-height:1!important}
  .st-key-week_nav_buttons [data-testid="column"]:nth-child(4) button:after{content:"S4";font-size:.60rem!important;line-height:1!important}
  .st-key-week_nav_buttons [data-testid="column"]:nth-child(5) button:after{content:"S5";font-size:.60rem!important;line-height:1!important}
  .st-key-week_nav_buttons [data-testid="column"]:nth-child(6) button:after{content:"S6";font-size:.60rem!important;line-height:1!important}
}
</style>""",unsafe_allow_html=True)
    base=json.loads((ROOT/"config.json").read_text(encoding="utf-8"))
    global BASE_SELLER_DEFAULTS
    BASE_SELLER_DEFAULTS=copy.deepcopy(base.get("vendedores",[]))
    force_remote_refresh = bool(st.session_state.pop("commercial_force_refresh", False))
    try:rows,cfg,metadata=load_published(base, force_refresh=force_remote_refresh)
    except Exception as exc:st.error(f"A base publicada não pôde ser carregada: {exc}");return
    incoming_token=st.query_params.get("auth")
    if not st.session_state.get("dashboard_autenticado",False) and incoming_token:
        restored_user=validate_dashboard_token(st,cfg,incoming_token)
        if restored_user:
            st.session_state.dashboard_autenticado=True
            st.session_state.dashboard_usuario=restored_user
            st.session_state.dashboard_auth_token=incoming_token
    if not st.session_state.get("dashboard_autenticado",False):
        render_login(st,cfg)
        return
    areas=["VISÃO GERAL","DIÁRIO","SEMANAL"]
    if st.session_state.get("area") not in areas+["GESTÃO"]:st.session_state.area="VISÃO GERAL"
    action=st.query_params.get("action")
    if action=="logout":
        for key in ("dashboard_autenticado","dashboard_usuario","dashboard_auth_token","seller_detail","gestor_autenticado","login_duplicate_first"):
            st.session_state.pop(key,None)
        st.session_state.area="VISÃO GERAL"
        st.query_params.clear()
        st.rerun()
    if action=="management":
        st.session_state.area="GESTÃO"
        try:del st.query_params["action"]
        except KeyError:pass
    user_name_raw=str(st.session_state.get("dashboard_usuario") or "Usuário autenticado")
    auth_token=st.session_state.get("dashboard_auth_token") or incoming_token or ""
    management_available=bool(manager_password(st))
    # Competência comercial selecionável: usa todos os meses disponíveis no histórico.
    # A seleção é apenas de consulta e não altera/sobrescreve os dados publicados.
    available_competences=sorted(
        {(int(x["data_venda"].year),int(x["data_venda"].month)) for x in rows},
        reverse=True,
    )
    current_competence=(int(cfg["ano"]),int(cfg["mes"]))
    if current_competence not in available_competences:
        available_competences.insert(0,current_competence)
    selected_competence=st.session_state.get("commercial_reference_month",current_competence)
    if selected_competence not in available_competences:
        selected_competence=current_competence
    cfg["ano"],cfg["mes"]=int(selected_competence[0]),int(selected_competence[1])
    # Para meses já encerrados, a consulta deve considerar o mês inteiro.
    # O limite diário configurado é usado somente para a competência corrente.
    today_ref=datetime.now(RECIFE_TZ).date()
    selected_period=(int(cfg["ano"]),int(cfg["mes"]))
    current_period=(today_ref.year,today_ref.month)
    if selected_period < current_period:
        if int(cfg["mes"]) == 12:
            next_month=date(int(cfg["ano"])+1,1,1)
        else:
            next_month=date(int(cfg["ano"]),int(cfg["mes"])+1,1)
        cfg["dia_referencia"]=(next_month-timedelta(days=1)).day
    data_until=max(
        (x["data_venda"] for x in rows
         if x["data_venda"].year==cfg["ano"] and x["data_venda"].month==cfg["mes"]),
        default=date(cfg["ano"],cfg["mes"],1),
    )
    updated=datetime.fromisoformat(metadata["atualizado_em"])
    if updated.tzinfo is not None:
        updated=updated.astimezone(RECIFE_TZ)
    month_names=("Janeiro","Fevereiro","Março","Abril","Maio","Junho","Julho","Agosto","Setembro","Outubro","Novembro","Dezembro")
    today=date.today()
    update_text=f"Atualizado hoje, {updated:%H:%M}" if updated.date()==today else f"Atualizado {updated:%d/%m}, {updated:%H:%M}"
    if data_until!=updated.date():update_text+=f" · Dados até {data_until:%d/%m}"
    competence_text=f"{month_names[int(cfg['mes'])-1]}/{cfg['ano']}"

    # Topo unificado conforme a referência visual, sem alterar dados ou regras.
    max_top_weeks=max(1,len(month_weeks(int(cfg["ano"]),int(cfg["mes"]))))
    current_top_week=weekly_current_index(cfg,max_top_weeks)
    week_labels=weekly_week_labels(cfg,max_top_weeks,current_top_week)
    weekly_state_key=f'weekly_top_selector_{cfg["ano"]}_{cfg["mes"]}_{current_top_week}'
    remembered_week=st.session_state.get("weekly_selected_label")
    default_week=remembered_week if remembered_week in week_labels else week_labels[current_top_week]

    selected_area=st.session_state.area
    selected_week=default_week

    # Cabeçalho institucional: somente identidade + conta. A navegação fica fora do bloco verde.
    st.markdown("""<style>
/* AJUSTE ESTRUTURAL FINAL DE TOPO + PERFORMANCE POR EQUIPE - 2026-08 */
/* FIX DEFINITIVO: BLOCOS TECNICOS DE CSS SEM ESPACO VERTICAL - 2026-08-24 */
/* Os vários st.markdown(<style>) anteriores não podem criar itens visuais no fluxo. */
[data-testid="stElementContainer"]:has(style){
  display:none!important;
  height:0!important;
  min-height:0!important;
  margin:0!important;
  padding:0!important;
}

/* Remove qualquer reserva estrutural acima do primeiro conteúdo útil. */
html,body,.stApp,[data-testid="stAppViewContainer"]{
  margin-top:0!important;
  padding-top:0!important;
}
[data-testid="stAppViewContainer"]>.main,
[data-testid="stMain"],
.stMain{
  margin-top:0!important;
  padding-top:0!important;
  top:0!important;
}
[data-testid="stHeader"]{
  position:static!important;
  inset:0!important;
  height:0!important;
  min-height:0!important;
  max-height:0!important;
  margin:0!important;
  padding:0!important;
  overflow:hidden!important;
}
[data-testid="stMainBlockContainer"],
[data-testid="stAppViewBlockContainer"],
section.main>div,
.main .block-container,
.block-container{
  margin-top:0!important;
  padding-top:.20rem!important;
}
@media(max-width:900px){
  [data-testid="stMainBlockContainer"],
  [data-testid="stAppViewBlockContainer"],
  section.main>div,
  .main .block-container,
  .block-container{
    margin-top:0!important;
    padding-top:.08rem!important;
  }
}
html,body{margin:0!important;padding:0!important}
[data-testid="stAppViewContainer"],
[data-testid="stAppViewContainer"]>.main,
[data-testid="stMain"],
[data-testid="stMainBlockContainer"],
[data-testid="stAppViewBlockContainer"],
section.main,
section.main>div,
.block-container{margin-top:0!important;padding-top:.30rem!important;min-height:0!important}
[data-testid="stHeader"]{height:0!important;min-height:0!important;max-height:0!important;margin:0!important;padding:0!important}
@media(max-width:900px){
  [data-testid="stMainBlockContainer"],[data-testid="stAppViewBlockContainer"],section.main>div,.block-container{padding-top:.15rem!important}
}
.pc-dashboard-teams-only{padding:10px 12px!important}
.pc-dashboard-teams-only .pc-team-grid{margin:0!important}
.pc-team-performance{display:flex;align-items:center;justify-content:space-between;gap:10px;margin-top:10px;padding-top:9px;border-top:1px solid #E8EDF4}
.pc-team-performance>small{font-size:.56rem;font-weight:850;letter-spacing:.035em;color:#64748B;white-space:nowrap}
.pc-team-performance>div{display:flex;align-items:center;gap:10px}
.pc-team-perf-item{display:inline-flex;align-items:center;gap:4px;color:#334155}
.pc-team-perf-item i{display:inline-block;width:8px;height:8px;border-radius:50%;flex:none}
.pc-team-perf-item b{font-size:.74rem;font-weight:900;line-height:1}
@media(max-width:700px){
  .pc-dashboard-teams-only{padding:8px!important}
  .pc-team-performance{margin-top:8px;padding-top:7px;gap:6px}
  .pc-team-performance>small{font-size:.49rem}
  .pc-team-performance>div{gap:7px}
  .pc-team-perf-item{gap:3px}.pc-team-perf-item i{width:7px;height:7px}.pc-team-perf-item b{font-size:.68rem}
}
@media(max-width:360px){.pc-team-performance{align-items:flex-start;flex-direction:column;gap:5px}}
</style>""",unsafe_allow_html=True)

    st.markdown("""<style>
/* CORREÇÃO FINAL DE DISTRIBUIÇÃO DAS SEMANAS NO MOBILE - baseada na validação visual */
@media(max-width:700px){
  .st-key-dashboard_view_controls .st-key-week_nav_buttons{
    width:100%!important;
    max-width:100%!important;
    min-width:0!important;
    overflow-x:auto!important;
    overflow-y:hidden!important;
    box-sizing:border-box!important;
    scrollbar-width:none!important;
    -webkit-overflow-scrolling:touch!important;
  }
  .st-key-dashboard_view_controls .st-key-week_nav_buttons::-webkit-scrollbar{display:none!important;}

  .st-key-dashboard_view_controls .st-key-week_nav_buttons > [data-testid="stVerticalBlock"]{
    width:auto!important;
    max-width:100%!important;
    min-width:0!important;
    overflow:visible!important;
  }

  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="stHorizontalBlock"]{
    display:flex!important;
    flex-direction:row!important;
    flex-wrap:nowrap!important;
    justify-content:flex-start!important;
    align-items:center!important;
    gap:1px!important;
    width:max-content!important;
    min-width:0!important;
    max-width:none!important;
    overflow:visible!important;
    margin:0!important;
    padding:0!important;
  }

  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="stHorizontalBlock"] > div[data-testid="column"]{
    flex:0 0 26px!important;
    width:26px!important;
    min-width:26px!important;
    max-width:26px!important;
    margin:0!important;
    padding:0!important;
  }

  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="column"] > div,
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton,
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton > div{
    width:26px!important;
    min-width:26px!important;
    max-width:26px!important;
    margin:0!important;
    padding:0!important;
  }

  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button{
    width:26px!important;
    min-width:26px!important;
    max-width:26px!important;
    height:25px!important;
    min-height:25px!important;
    max-height:25px!important;
    margin:0!important;
    padding:0 1px!important;
    font-size:.50rem!important;
    line-height:1!important;
    justify-content:center!important;
    box-sizing:border-box!important;
  }
}
@media(max-width:390px){
  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="stHorizontalBlock"] > div[data-testid="column"],
  .st-key-dashboard_view_controls .st-key-week_nav_buttons [data-testid="column"] > div,
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton,
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton > div,
  .st-key-dashboard_view_controls .st-key-week_nav_buttons .stButton button{
    flex-basis:24px!important;
    width:24px!important;
    min-width:24px!important;
    max-width:24px!important;
  }
}
</style>""",unsafe_allow_html=True)

    with st.container(key="cdt_top_header"):
        header_left,header_account=st.columns([7.7,2.3],vertical_alignment="top")
        with header_left:
            st.markdown(
                '<div class="cdt-brandline">CARTÃO DE TODOS</div>'
                '<div class="cdt-title">PAINEL DE RESULTADOS</div>'
                '<div class="cdt-unit-emphasis">AFOGADOS</div>',
                unsafe_allow_html=True
            )
        with header_account:
            account_label=f"◉ {user_name_raw} ⌄"
            with st.popover(account_label,use_container_width=True):
                st.caption(user_name_raw)
                if management_available and st.button("Gestão",key="cdt_menu_management",use_container_width=True):
                    st.session_state.dashboard_sector="COMERCIAL"
                    st.session_state.area="GESTÃO"
                    st.rerun()
                if management_available and st.button("Gestão da Conciliação",key="cdt_menu_conc_management",use_container_width=True):
                    st.session_state.dashboard_sector="CONCILIAÇÃO"
                    st.session_state.conc_management=True
                    st.rerun()
                if st.button("Sair",key="cdt_menu_logout",use_container_width=True):
                    for key in ("dashboard_autenticado","dashboard_usuario","dashboard_auth_token","seller_detail","gestor_autenticado","login_duplicate_first"):
                        st.session_state.pop(key,None)
                    st.session_state.area="VISÃO GERAL"
                    st.query_params.clear()
                    st.rerun()

    sector=st.radio("Setor",("COMERCIAL","CONCILIAÇÃO"),horizontal=True,key="dashboard_sector")
    if sector=="CONCILIAÇÃO":
        from conciliacao_ui import render_conciliacao
        render_conciliacao(st,cfg.get("conciliacao_registry",{}),
                          lambda registry:save_conciliation_settings(base,registry=registry),manager_password(st),
                          goals=cfg.get("conciliacao_goals",{}),
                          save_goals=lambda goals:save_conciliation_settings(base,goals=goals))
        return

    # Seletor pequeno e discreto imediatamente antes do conteúdo principal.
    if st.session_state.area!="GESTÃO":
        with st.container(key="dashboard_view_controls"):
            nav_col,update_col,month_col,spacer_col=st.columns([2.15,2.05,1.15,4.65],vertical_alignment="center")
            with nav_col:
                with st.container(key="top_nav_buttons"):
                    nav_a,nav_b,nav_c=st.columns(3,gap="small")
                    with nav_a:
                        if st.button("VISÃO GERAL",key="nav_visao_btn",use_container_width=True,type="primary" if st.session_state.area=="VISÃO GERAL" else "secondary"):
                            selected_area="VISÃO GERAL"
                    with nav_b:
                        if st.button("DIÁRIO",key="nav_diario_btn",use_container_width=True,type="primary" if st.session_state.area=="DIÁRIO" else "secondary"):
                            selected_area="DIÁRIO"
                    with nav_c:
                        if st.button("SEMANAL",key="nav_semanal_btn",use_container_width=True,type="primary" if st.session_state.area=="SEMANAL" else "secondary"):
                            selected_area="SEMANAL"
            with update_col:
                st.markdown(f'<div class="header-meta header-update">{html.escape(update_text)}</div>',unsafe_allow_html=True)
            with month_col:
                month_options=[(year,month) for year,month in available_competences]
                month_labels=[f"{month_names[month-1]}/{year}" for year,month in month_options]
                current_index=month_options.index((int(cfg["ano"]),int(cfg["mes"])))
                selected_label=st.selectbox(
                    "Mês de referência",
                    month_labels,
                    index=current_index,
                    key="commercial_reference_month_label",
                    label_visibility="collapsed",
                )
                selected_index=month_labels.index(selected_label)
                selected_value=month_options[selected_index]
                if selected_value != st.session_state.get("commercial_reference_month",(int(cfg["ano"]),int(cfg["mes"]))):
                    st.session_state["commercial_reference_month"]=selected_value
                    st.session_state["weekly_selected_label"]=None
                    st.rerun()
            with spacer_col:
                st.empty()

            # As semanas existem somente na visualização Semanal; em Visão Geral não são renderizadas nem reservam espaço.
            if st.session_state.area=="SEMANAL":
                with st.container(key="week_nav_buttons"):
                    week_cols=st.columns(len(week_labels),gap="small")
                    for week_i,(week_col,week_label) in enumerate(zip(week_cols,week_labels)):
                        with week_col:
                            mobile_week_label=f"S{week_i+1}"
                            if st.button(mobile_week_label,key=f"week_btn_{week_i}",use_container_width=False,type="primary" if week_label==default_week else "secondary"):
                                selected_week=week_label
                st.session_state["weekly_selected_label"]=selected_week
    else:
        selected_area="GESTÃO"

    if st.session_state.area=="GESTÃO":
        render_management(st,base,rows,cfg,metadata)
        return

    if selected_area and selected_area != st.session_state.area:
        st.session_state.area=selected_area
        st.rerun()
    area=st.session_state.area
    try:summary,all_days,elapsed,official=summarize(rows,cfg); apply_team_labels(summary,cfg)
    except Exception as exc:st.error(f"Falha ao processar relatório: {exc}");return
    team=regular(summary); total=sum(x["vendas"] for x in summary); projection=sum(x["projecao"] for x in summary); neo=sum(x["neo"] for x in summary); color=lambda x:performance(x["media"])[1]
    # Abrir detalhamento somente após clique explícito no vendedor.
    # Limpa estado legado para filtros/equipe não reabrirem o último popup.
    st.session_state.pop("seller_detail",None)
    requested_seller=st.query_params.get("seller")
    if requested_seller:
        try:del st.query_params["seller"]
        except KeyError:pass
        detail=next((x for x in team if normalize_text(x["vendedor"])==normalize_text(requested_seller)),None)
        if detail:open_seller_dialog(st,detail)
    if area=="VISÃO GERAL":
        st.markdown(executive_kpis_html(cfg,total,projection,neo,team),unsafe_allow_html=True)
        st.markdown('<div class="section">Ranking da equipe</div>',unsafe_allow_html=True)
        team_filter=st.selectbox("Filtrar ranking por equipe",("TODAS AS EQUIPES",)+TEAM_OPTIONS,key="ranking_team_filter",label_visibility="collapsed")
        filtered_team=team if team_filter=="TODAS AS EQUIPES" else [x for x in team if x.get("equipe")==team_filter]
        ranking=sorted(filtered_team,key=lambda x:(x["vendas"],x["projecao"]),reverse=True); st.markdown(ranking_html(ranking,auth_token),unsafe_allow_html=True)
        st.markdown('<div class="section">Produção por canal</div>',unsafe_allow_html=True); channels={name:0 for name in ("VENDEDORES FRANQUIA","CANAL NACIONAL")}
        for item in summary:
            name=channel_name(item)
            if name in channels:channels[name]+=item["vendas"]
        st.markdown(production_channel_dashboard_html(channels,total,summary,cfg,data_until,updated,team),unsafe_allow_html=True)
        render_general_report(st,team,rows,cfg,summary,all_days,elapsed,official,color)
    elif area=="DIÁRIO":
        reference_day=datetime.now(RECIFE_TZ).date()
        daily_ranking,day_week_index,day_week_ranges=daily_ranking_rows(team,rows,cfg,reference_day)
        if not daily_ranking:st.warning("Nenhum vendedor local ativo.");return
        st.markdown(daily_ranking_html(daily_ranking,reference_day,day_week_index,day_week_ranges),unsafe_allow_html=True)
        download_general,download_internal,download_external=st.columns(3,gap="small")
        with download_general:
            st.download_button(
                "BAIXAR GERAL",
                data=daily_ranking_png(daily_ranking,reference_day,day_week_index,day_week_ranges),
                file_name=f"ranking-vendas-{reference_day:%Y-%m-%d}.png",
                mime="image/png",
                key="download_daily_ranking_png",
                use_container_width=True,
            )
        with download_internal:
            st.download_button(
                "BAIXAR EQUIPE INTERNA",
                data=daily_ranking_png(daily_ranking,reference_day,day_week_index,day_week_ranges,"Equipe Interna"),
                file_name=f"ranking-equipe-interna-{reference_day:%Y-%m-%d}.png",
                mime="image/png",
                key="download_daily_internal_png",
                use_container_width=True,
            )
        with download_external:
            st.download_button(
                "BAIXAR EQUIPE EXTERNA",
                data=daily_ranking_png(daily_ranking,reference_day,day_week_index,day_week_ranges,"Equipe Externa"),
                file_name=f"ranking-equipe-externa-{reference_day:%Y-%m-%d}.png",
                mime="image/png",
                key="download_daily_external_png",
                use_container_width=True,
            )
    elif area=="SEMANAL":
        if not team:st.warning("Nenhum vendedor local ativo.");return
        max_weeks=max(len(x.get("semanas",[])) for x in team)
        current_index=weekly_current_index(cfg,max_weeks)
        current_labels=weekly_week_labels(cfg,max_weeks,current_index)
        selected_week=st.session_state.get("weekly_selected_label")
        if selected_week not in current_labels:selected_week=current_labels[current_index]
        week_index=current_labels.index(selected_week)
        is_current=(week_index==current_index)
        st.markdown('<div class="section weekly-rank-title">Ranking da semana</div>',unsafe_allow_html=True)
        st.markdown(weekly_rank_gamified_html(team,week_index,cfg,is_current),unsafe_allow_html=True)
        st.download_button(
            "BAIXAR RANKING DA PREMIAÇÃO",
            data=weekly_prize_ranking_png(team,week_index,cfg),
            file_name=f"ranking-premiacao-s{week_index+1}-{int(cfg['ano'])}-{int(cfg['mes']):02d}.png",
            mime="image/png",
            key="download_weekly_prize_ranking_png",
            use_container_width=True,
        )

if __name__=="__main__":render_app()