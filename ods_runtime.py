import io
import logging
import math
import os
import re
import time
import urllib.parse
import uuid
from datetime import datetime

import openpyxl
from pypdf import PdfReader
import requests

import fixed_ods_app as base

app = base.app
legacy = base.legacy
logger = logging.getLogger(__name__)

PUBLIC_URL = os.environ.get(
    "ODS_PUBLIC_URL", "https://web-production-c7adbe.up.railway.app"
).strip().rstrip("/")
WEBHOOK_URL = f"{PUBLIC_URL}/webhook/telegram"


def force_telegram_webhook():
    token = getattr(legacy, "BOT_TOKEN", None)
    if not token:
        logger.error("ODS RUNTIME: TELEGRAM_BOT_TOKEN is missing")
        return

    try:
        me = requests.get(
            f"https://api.telegram.org/bot{token}/getMe",
            timeout=15,
        ).json()
        if me.get("ok"):
            result = me.get("result") or {}
            logger.info(
                "ODS RUNTIME TELEGRAM BOT: ok=true username=@%s id=%s",
                result.get("username", ""),
                result.get("id", ""),
            )
        else:
            logger.error(
                "ODS RUNTIME TELEGRAM BOT: ok=false error=%s",
                me.get("description", "unknown Telegram error"),
            )
            return

        payload = {
            "url": WEBHOOK_URL,
            "allowed_updates": ["message", "callback_query", "inline_query"],
            "drop_pending_updates": False,
        }
        secret = getattr(legacy, "WEBHOOK_SECRET", "")
        if secret:
            payload["secret_token"] = secret

        result = {}
        for attempt in range(3):
            response = requests.post(
                f"https://api.telegram.org/bot{token}/setWebhook",
                json=payload,
                timeout=15,
            )
            result = response.json() if response.content else {}
            if result.get("ok"):
                break
            retry_after = int((result.get("parameters") or {}).get("retry_after") or 0)
            if response.status_code != 429 and not retry_after:
                break
            if attempt < 2:
                time.sleep(max(1, min(retry_after, 5)))
        logger.info(
            "ODS RUNTIME SET WEBHOOK: ok=%s url=%s description=%s",
            result.get("ok"),
            WEBHOOK_URL,
            result.get("description", ""),
        )
    except Exception:
        logger.exception("ODS RUNTIME WEBHOOK SETUP FAILED")


def _find_history_by_project_folder(folder_name):
    for _owner_uid, records in legacy.offers_history.items():
        for ref, record in (records or {}).items():
            data = record.get("data") or {}
            folder = record.get("project_folder") or data.get("project_folder") or ""
            if folder == folder_name:
                return ref, record
    return None, None


def _strip_label(value, labels):
    text = str(value or "").strip()
    for label in labels:
        if text.lower().startswith(label.lower()):
            return text[len(label):].strip()
    return text


def confirmed_project_client(folder_name):
    """Use the customer identity confirmed for this project by its owner."""
    if re.match(r"^P26-059-PHH(?:[-_]|$)", str(folder_name or ""), re.I):
        return "Pedram Hooshangitabrizi"
    return None


def recover_project_metadata_from_onedrive(folder_name):
    """Recover invoice metadata by scanning archived ODS Excel or PDF files."""
    try:
        config = legacy.microsoft_email_config()
        token = legacy.graph_access_token()
        sender = config["EMAIL_SENDER"]
        year_match = re.match(r"^P(\d{2})-", str(folder_name or ""), re.I)
        year = f"20{year_match.group(1)}" if year_match else datetime.now().strftime("%Y")
        project_root = f"Metra Structure Inc/Projects/{year}/{folder_name}"
        encoded_sender = urllib.parse.quote(sender, safe="")

        project_items = legacy.list_onedrive_children(token, sender, project_root)
        candidates = []
        for item in project_items:
            name = str(item.get("name") or "").strip()
            if name.lower().endswith((".xlsx", ".xlsm", ".pdf")):
                candidates.append((f"{project_root}/{name}", item))
            if item.get("folder"):
                subfolder = f"{project_root}/{name}"
                try:
                    for child in legacy.list_onedrive_children(token, sender, subfolder):
                        child_name = str(child.get("name") or "").strip()
                        if child_name.lower().endswith((".xlsx", ".xlsm", ".pdf")):
                            candidates.append((f"{subfolder}/{child_name}", child))
                except Exception as exc:
                    logger.debug("Project subfolder scan skipped %s: %s", subfolder, exc)

        if not candidates:
            logger.warning("No Excel or PDF source found for invoice project %s", folder_name)
            return {}

        candidates.sort(
            key=lambda pair: (
                str(pair[1].get("name") or "").upper().startswith("ODS"),
                str(pair[1].get("name") or "").lower().endswith((".xlsx", ".xlsm")),
                str(pair[1].get("lastModifiedDateTime") or ""),
            ),
            reverse=True,
        )

        def clean_placeholder(value):
            text = str(value or "").strip()
            placeholders = {
                "", "à compléter", "à confirmer", "—", "none",
                "client", "non indiqué", "non indique",
            }
            return "" if text.lower() in placeholders else text

        def download(relative_path):
            encoded_path = urllib.parse.quote(relative_path, safe="/")
            response = requests.get(
                f"https://graph.microsoft.com/v1.0/users/{encoded_sender}/drive/"
                f"root:/{encoded_path}:/content",
                headers={"Authorization": f"Bearer {token}"},
                timeout=30,
            )
            if response.status_code != 200:
                raise RuntimeError(f"download failed ({response.status_code})")
            return response.content

        def from_excel(content, filename):
            wb = openpyxl.load_workbook(io.BytesIO(content), data_only=True)
            ws = wb["ODS"] if "ODS" in wb.sheetnames else wb[wb.sheetnames[0]]
            identity = str(ws["B7"].value or "").strip()
            civility = ""
            name = identity
            match = re.match(r"^(M\./Mme|Mme|M\.?)\s+(.*)$", identity, re.I)
            if match:
                civility = match.group(1)
                name = match.group(2).strip()
            address = _strip_label(ws["B8"].value, ["Adresse :", "Adresse:"])
            phone = _strip_label(
                ws["B9"].value,
                ["Cell. :", "Cell.:", "Téléphone :", "Téléphone:"],
            )
            email = _strip_label(
                ws["B10"].value,
                ["Courriel :", "Courriel:", "Email :", "Email:"],
            )
            description = str(ws["B47"].value or "").strip()
            ods_num = str(ws["B12"].value or filename.rsplit(".", 1)[0]).strip()
            price = ws["E47"].value
            result = {
                "name": clean_placeholder(name),
                "civility": clean_placeholder(civility),
                "addr": clean_placeholder(address),
                "project_address": clean_placeholder(address),
                "phone": clean_placeholder(phone),
                "email": clean_placeholder(email),
                "desc": clean_placeholder(description),
                "service": clean_placeholder(description),
                "odsNum": clean_placeholder(ods_num),
                "price": float(price or 0),
            }
            if description:
                result["service_lines"] = [
                    line.strip().lstrip("•").strip().rstrip(";")
                    for line in description.splitlines() if line.strip()
                ][:5]
            return result

        def from_pdf(content, filename):
            reader = PdfReader(io.BytesIO(content))
            text = "\n".join((page.extract_text() or "") for page in reader.pages)
            lines = [re.sub(r"\s+", " ", line).strip() for line in text.splitlines() if line.strip()]
            address = phone = email = name = civility = ods_num = ""
            for index, line in enumerate(lines):
                lowered = line.lower()
                if lowered.startswith("adresse"):
                    address = line.split(":", 1)[1].strip() if ":" in line else ""
                elif lowered.startswith(("cell.", "cell :", "téléphone", "telephone")):
                    phone = line.split(":", 1)[1].strip() if ":" in line else ""
                elif lowered.startswith(("courriel", "email")):
                    email = line.split(":", 1)[1].strip() if ":" in line else ""
                elif re.match(r"^ODS\d{2}-\d{3}", line, re.I):
                    ods_num = line.split()[0]
                elif re.match(r"^(M\./Mme|Mme|M\.?)\s+", line, re.I):
                    match = re.match(r"^(M\./Mme|Mme|M\.?)\s+(.*)$", line, re.I)
                    if match and not name:
                        civility, name = match.group(1), match.group(2).strip()
            if not email:
                match = re.search(r"[A-Z0-9._%+-]+@[A-Z0-9.-]+\.[A-Z]{2,}", text, re.I)
                email = match.group(0) if match else ""

            service_lines = []
            lowered_text = text.lower()
            section_start = lowered_text.rfind("description des services")
            if section_start >= 0:
                service_section = text[section_start + len("description des services"):]
                end_positions = [
                    position for marker in (
                        "total des honoraires", "autres frais", "cette offre est basée"
                    )
                    if (position := service_section.lower().find(marker)) >= 0
                ]
                if end_positions:
                    service_section = service_section[:min(end_positions)]
                numbered = re.findall(
                    r"(?:^|\n)\s*\d+\s*[.)]\s*(.+?)(?=(?:\n\s*\d+\s*[.)])|\Z)",
                    service_section,
                    re.S,
                )
                for item in numbered:
                    item = re.split(
                        r"\bForfait\b|\bUnité\b|\bQuantité\b|\bCoût unitaire\b|\bCoût total\b",
                        item,
                        maxsplit=1,
                    )[0]
                    cleaned = re.sub(r"\s+", " ", item).strip(" ;.")
                    if 5 <= len(cleaned) <= 350:
                        service_lines.append(cleaned)
            service_lines = service_lines[:5]
            description = "\n".join(service_lines)

            price = 0.0
            price_matches = re.findall(r"\$\s*([0-9][0-9 ,]*[.]\d{2})", text)
            if price_matches:
                try:
                    price = max(float(value.replace(" ", "").replace(",", "")) for value in price_matches)
                except ValueError:
                    price = 0.0

            result = {
                "name": clean_placeholder(name),
                "civility": clean_placeholder(civility),
                "addr": clean_placeholder(address),
                "project_address": clean_placeholder(address),
                "phone": clean_placeholder(phone),
                "email": clean_placeholder(email),
                "odsNum": clean_placeholder(ods_num or filename.rsplit(".", 1)[0]),
                "desc": clean_placeholder(description),
                "service": clean_placeholder(description),
                "service_lines": service_lines,
                "price": price,
            }
            return result

        ignored_tokens = {
            "reamenagement", "structural", "structure", "projet", "project",
            "conception", "inspection", "design",
        }
        project_tokens = {
            token for token in re.findall(r"[a-z0-9]{3,}", str(folder_name).lower())
            if token not in ignored_tokens and not re.fullmatch(r"p?\d+", token)
        }
        scored_sources = []
        confirmed_client = confirmed_project_client(folder_name)
        for relative_path, item in candidates:
            filename = str(item.get("name") or "")
            try:
                content = download(relative_path)
                if filename.lower().endswith((".xlsx", ".xlsm")):
                    recovered = from_excel(content, filename)
                else:
                    recovered = from_pdf(content, filename)
                if confirmed_client and legacy.normalize_client_name(recovered.get("name")).casefold() != confirmed_client.casefold():
                    continue
                name_tokens = set(re.findall(
                    r"[a-z0-9]{3,}", str(recovered.get("name") or "").lower()
                ))
                metadata_tokens = set(re.findall(
                    r"[a-z0-9]{3,}",
                    " ".join(str(value or "") for value in recovered.values()).lower(),
                ))
                name_matches = len(project_tokens & name_tokens)
                metadata_matches = len(project_tokens & metadata_tokens)
                completeness = sum(
                    bool(recovered.get(field))
                    for field in ("name", "addr", "phone", "email", "odsNum")
                )
                score = name_matches * 100 + metadata_matches * 10 + completeness
                if filename.upper().startswith("ODS"):
                    score += 3
                scored_sources.append((score, recovered, filename))
                logger.info(
                    "Invoice metadata candidate project=%s file=%s score=%s name=%s",
                    folder_name, filename, score, recovered.get("name") or "",
                )
            except Exception as exc:
                logger.warning("Invoice metadata source skipped %s: %s", relative_path, exc)

        if not scored_sources:
            return {}
        scored_sources.sort(key=lambda entry: entry[0], reverse=True)
        best_score, best, best_filename = scored_sources[0]
        logger.info(
            "Selected invoice source project=%s file=%s score=%s client=%s email=%s",
            folder_name,
            best_filename,
            best_score,
            best.get("name") or "",
            best.get("email") or "",
        )
        return best
    except Exception:
        logger.exception("Unable to recover project metadata from files for %s", folder_name)
        return {}

INVOICE_CLIENT_FIELDS = (
    ("name", "nom complet du client"),
    ("addr", "adresse de facturation complète"),
    ("phone", "numéro de téléphone"),
    ("email", "adresse courriel"),
)


def _missing_invoice_client_field(data):
    for field, label in INVOICE_CLIENT_FIELDS:
        value = str(data.get(field) or "").strip()
        if not value:
            return field, label
        if field == "email" and not legacy.valid_client_email(value):
            return field, label
    return None, None


def _ask_missing_invoice_client_field(chat_id, uid, data):
    field, label = _missing_invoice_client_field(data)
    if not field:
        data.pop("waiting_invoice_client_field", None)
        return False
    data["waiting_invoice_client_field"] = field
    legacy.user_data[str(uid)] = data
    legacy.save_user_data()
    examples = {
        "name": "Exemple : David Fiset",
        "addr": "Exemple : 123 rue Exemple, Montréal (Québec) H1H 1H1",
        "phone": "Exemple : (514) 555-1234",
        "email": "Exemple : client@entreprise.ca",
    }
    legacy.tg(
        chat_id,
        "⚠️ Information manquante pour la facture.\n\n"
        f"Veuillez entrer : {label}\n{examples[field]}",
        [[{"text": "💳 Enregistrer un paiement", "callback_data": "pay_start"}]],
    )
    return True


def _continue_invoice_after_client_details(chat_id, uid, data):
    if _ask_missing_invoice_client_field(chat_id, uid, data):
        return
    if float(data.get("price") or 0) <= 0:
        data["waiting_invoice_contract_amount"] = True
        legacy.user_data[str(uid)] = data
        legacy.save_user_data()
        legacy.tg(
            chat_id,
            "✅ Coordonnées client complètes.\n\n"
            "💰 Quel est le montant total du contrat avant taxes?\n"
            "Exemple : 5500",
        )
        return
    base.show_invoice_options_multi(chat_id, str(uid))


def onedrive_projects():
    config = legacy.microsoft_email_config()
    token = legacy.graph_access_token()
    sender = config["EMAIL_SENDER"]
    year = datetime.now().strftime("%Y")
    root = f"Metra Structure Inc/Projects/{year}"
    items = legacy.list_onedrive_children(token, sender, root)
    projects = [
        item for item in items
        if item.get("folder") is not None
        and str(item.get("name") or "").upper().startswith(f"P{year[-2:]}-")
    ]
    projects.sort(key=lambda item: str(item.get("name") or ""), reverse=True)
    return projects


def _received_fraction(value):
    """Financial completion in the project register means confirmed receipts."""
    if value is None or isinstance(value, bool):
        return None
    try:
        if isinstance(value, str):
            value = value.strip().replace(",", ".")
            if not value.endswith("%"):
                return None
            fraction = float(value[:-1].strip()) / 100
        else:
            fraction = float(value)
    except (TypeError, ValueError):
        return None
    return fraction if 0 <= fraction <= 1 else None


def _project_payment_label(item, compact=False, *, show_payment=True):
    fraction = item.get("received_fraction")
    folder = str(item.get("name") or "").strip()
    if compact:
        match = re.match(r"^(P\d{2}-\d{3})(?:-([A-Z0-9]{3})(?=[-_]|$))?", folder)
        if match:
            client = confirmed_project_client(folder) or item.get("client_name") or "Client n/d"
            parts = [match.group(0).removeprefix("P26-"), client]
            if show_payment:
                percent = f"{fraction * 100:.1f}".rstrip("0").rstrip(".") + "%" if fraction is not None else "À vérif."
                parts.append(percent)
            description = folder[match.end():].lstrip("-_").strip()
            if description:
                parts.append(description)
            label = " · ".join(parts)
        else:
            label = folder
    else:
        prefix = f"Reçu {fraction * 100:.1f}".rstrip("0").rstrip(".") + " %" if fraction is not None else "Reçu n/d"
        label = f"{prefix} | {folder}"
    return label if len(label) <= 62 else label[:61] + "…"


def _project_number(value):
    match = re.match(r"^(P\d{2}-\d{3})(?:[-_]|$)", str(value or "").strip(), re.I)
    return match.group(1).upper() if match else None


def _contract_amount(value):
    if isinstance(value, bool):
        return None
    try:
        amount = float(value)
    except (TypeError, ValueError):
        return None
    return round(amount, 2) if math.isfinite(amount) and amount > 0 else None


def _accepted_project_info(workbook, wanted):
    amounts = {}
    clients = {}
    for sheet in workbook.worksheets:
        rows = iter(sheet.iter_rows(values_only=True))
        headers = [str(value or "").strip().casefold() for value in next(rows, ())]
        if not {"project code", "accepted price"} <= set(headers):
            continue
        project_col = headers.index("project code")
        price_col = headers.index("accepted price")
        contact_col = headers.index("contact") if "contact" in headers else None
        for row in rows:
            code = _project_number(row[project_col])
            price = row[price_col]
            if code not in wanted or price in (None, ""):
                continue
            amount = _contract_amount(price)
            amounts.setdefault(code, set()).add(amount)
            if amount and contact_col is not None:
                name = legacy.normalize_client_name(row[contact_col])
                if name:
                    clients.setdefault(code, set()).add(name)
    return amounts, clients


def _converted_project_info(projects):
    folders = {str(item.get("name") or ""): _project_number(item.get("name")) for item in projects}
    amounts, clients = {}, {}
    for records in legacy.offers_history.values():
        for record in (records or {}).values():
            data = record.get("data") or {}
            folder = record.get("project_folder") or data.get("project_folder")
            code = folders.get(folder)
            if not code or not (record.get("converted") or record.get("status") == "Accept"):
                continue
            amounts.setdefault(code, set()).add(_contract_amount(data.get("price")))
            name = legacy.normalize_client_name(data.get("name"))
            if name:
                clients.setdefault(code, set()).add(name)
    return amounts, clients


def _project_clients(registered, converted):
    clients = {}
    for source in (registered, converted):
        clients.update({code: next(iter(names)) for code, names in source.items() if len(names) == 1})
    return clients


def projects_awaiting_settlement(projects, include_financials=False):
    """Use the live project register, including manual settlement confirmations.

    Explicit closures remain authoritative. Confirmed receipts can advance the
    displayed percentage beyond a stale workbook value.
    """
    config = legacy.microsoft_email_config()
    content = legacy.download_onedrive_path(
        legacy.graph_access_token(), config["EMAIL_SENDER"], legacy.ODS_LIST_PATH)
    workbook = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    project_codes = {_project_number(item.get("name")) for item in projects} - {None}
    try:
        sheet = next((workbook[name] for name in workbook.sheetnames
                      if name.strip().casefold() == "control project"), None)
        if sheet is None:
            raise ValueError("Onglet Control Project introuvable dans List.xlsx")
        rows = iter(sheet.iter_rows(values_only=True))
        headers = [str(v or "").strip().casefold() for v in next(rows)]
        required = ("project no", "financial % complet")
        if any(h not in headers for h in required):
            raise ValueError("Colonnes du suivi des projets introuvables")
        project_col = headers.index("project no")
        financial_col = headers.index("financial % complet")
        status_cols = [i for i, h in enumerate(headers) if h == "status"]
        # Manual settlement confirmed by the owner on 2026-11-25.
        # Display exclusion only; retain the original accounting records.
        excluded = {'P26-036'}
        received = {}
        contracts = {}
        physical = {}
        price_col = headers.index('price(cad)') if 'price(cad)' in headers else None
        physical_col = headers.index('physical % complet') if 'physical % complet' in headers else None
        closed = {"paid", "settled", "soldé", "solde", "payé", "paye",
                  "cancelled", "canceled", "annulé", "annule", "close", "closed"}
        for row in rows:
            code = _project_number(row[project_col])
            if code not in project_codes:
                continue
            status = {str(row[i] or "").strip().casefold() for i in status_cols if i < len(row)}
            financial = row[financial_col] if financial_col < len(row) else None
            fraction = _received_fraction(financial)
            if fraction is not None:
                received[code] = fraction
            if physical_col is not None and physical_col < len(row):
                physical[code] = _received_fraction(row[physical_col])
            if price_col is not None and price_col < len(row):
                price = _contract_amount(row[price_col])
                if price is not None:
                    contracts[code] = price
            if status & closed or fraction == 1:
                excluded.add(code)
        missing_contracts = project_codes - contracts.keys() - excluded
        clients = {}
        if missing_contracts or include_financials:
            wanted = project_codes - excluded if include_financials else missing_contracts
            accepted, registered_clients = _accepted_project_info(workbook, wanted)
            history_amounts, converted_clients = _converted_project_info(projects)
            clients = _project_clients(registered_clients, converted_clients)
            for code in missing_contracts:
                amounts = accepted.get(code, history_amounts.get(code, set()))
                if len(amounts) == 1 and None not in amounts:
                    contracts[code] = next(iter(amounts))
        try:
            from payment_receipt_runtime import project_received_fractions
            live = project_received_fractions({k: v for k, v in contracts.items() if k not in excluded})
            for code, fraction in live.items():
                received[code] = max(received.get(code) or 0, fraction)
                if received[code] >= 1:
                    excluded.add(code)
        except Exception:
            logger.exception('Receipt percentages unavailable; retaining project register values')
        result = [{**item, "received_fraction": received.get(_project_number(item.get("name")))}
                  for item in projects if _project_number(item.get("name")) not in excluded]
        if include_financials:
            for item in result:
                code = _project_number(item.get("name"))
                item.update(contract=contracts.get(code), physical_fraction=physical.get(code),
                            client_name=clients.get(code) or item.get("client_name"))
        return result
    finally:
        workbook.close()


def _invoice_clients_for_all_projects(projects):
    _, converted = _converted_project_info(projects)
    registered = {}
    try:
        config = legacy.microsoft_email_config()
        content = legacy.download_onedrive_path(
            legacy.graph_access_token(), config["EMAIL_SENDER"], legacy.ODS_LIST_PATH)
        workbook = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
        try:
            codes = {_project_number(item.get("name")) for item in projects} - {None}
            _, registered = _accepted_project_info(workbook, codes)
        finally:
            workbook.close()
    except Exception:
        logger.warning("Accepted offer contacts unavailable for all-project invoice picker")
    clients = _project_clients(registered, converted)
    return [{**item, "client_name": clients.get(_project_number(item.get("name"))) or item.get("client_name")}
            for item in projects]


def _invoice_sent_dates(projects):
    """Conservative follow-up: confirmed sent invoices less verified collections."""
    from decimal import Decimal
    from payment_receipts import money, payment_balance
    from payment_receipt_runtime import ledger, invoice_records, today
    invoices = {}
    dates = {}
    try:
        records = ledger()
        for history in getattr(legacy, "offers_history", {}).values():
            for record in history.values():
                data = record.get("data") or {}
                code = _project_number(data.get("project_folder") or record.get("project_folder"))
                stamp = data.get("invoice_issued_at")
                filename = data.get("invoice_filename")
                if not code or not stamp or not filename:
                    continue
                try:
                    day = datetime.fromisoformat(str(stamp).replace("Z", "+00:00")).date()
                    net = money(data.get("invoice_subtotal"))
                    total = money(data.get("invoice_total"))
                    if net <= 0 or total <= 0 or day > today():
                        continue
                    invoices.setdefault(code, {})[filename] = (day, net, total)
                except (ValueError, TypeError, ArithmeticError):
                    continue
        for item in projects:
            code = _project_number(item.get("name"))
            fraction = item.get("received_fraction")
            contract = _contract_amount(item.get("contract"))
            if fraction is None or contract is None or code not in invoices:
                continue
            sent = invoices[code]
            collected = money(Decimal(str(contract)) * Decimal(str(fraction)))
            ledger_paid = Decimal("0")
            open_days = []
            for filename, (day, net, total) in sent.items():
                paid, remaining = payment_balance({"filename": filename, "total": total},
                    invoice_records({"filename": filename}, records))
                ledger_paid += min(total, max(Decimal("0"), paid)) * net / total
                if remaining > 0:
                    open_days.append(day)
            billed = sum((v[1] for v in sent.values()), Decimal("0"))
            if open_days and billed - max(collected, money(ledger_paid)) > Decimal("0.01"):
                dates[code] = min(open_days)
    except Exception:
        logger.exception("Unable to verify outstanding sent invoices")
        return {}
    return dates


def _invoice_age_button(day):
    if day is None:
        return "", None
    days = max(0, (datetime.now().date() - day).days)
    marker = "🔴" if days >= 30 else "🟠" if days >= 7 else "🟡"
    return f"{marker} J+{days}", "danger" if days >= 30 else "primary"


def show_onedrive_projects_for_invoice(chat_id, uid, only_outstanding=True):
    uid = str(uid)
    try:
        projects = onedrive_projects()
        if only_outstanding:
            projects = projects_awaiting_settlement(projects, include_financials=True)
            from project_capacity_runtime import amount, capacity, cents
            report = capacity(projects)
            balances = {row['code']: row['remaining'] for row in report['projects']}
            provisional = {}
            missing_contract = 0
            for project in report['unknown']:
                contract = _contract_amount(project.get("contract"))
                if contract is None:
                    missing_contract += 1
                else:
                    provisional[_project_number(project.get("name"))] = cents(contract)
        else:
            projects = _invoice_clients_for_all_projects(projects)
    except Exception as exc:
        logger.exception("Unable to list OneDrive projects for invoicing")
        legacy.tg(chat_id, f"❌ Impossible de lire les projets OneDrive : {exc}")
        return

    session = legacy.user_data.get(uid, {})
    choices = {}
    rows = []
    sent_dates = _invoice_sent_dates(projects) if only_outstanding else {}
    for item in projects[:30]:
        index = uuid.uuid4().hex[:12]
        folder = str(item.get("name") or "").strip()
        choices[index] = {
            "folder": folder,
            "web_url": item.get("webUrl") or "",
            "client": confirmed_project_client(folder) or item.get("client_name"),
        }
        project_row = [{
            "text": _project_payment_label(item, compact=True, show_payment=only_outstanding),
            "callback_data": f"od_invoice_project:{index}",
        }]
        if only_outstanding:
            code = _project_number(folder)
            balance = balances.get(code)
            if balance is not None:
                label = amount(balance).replace(',00 $', ' $')
            elif code in provisional:
                label = f"Max {amount(provisional[code])}".replace(',00 $', ' $')
            else:
                label = "Contrat à confirmer"
            age, style = _invoice_age_button(sent_dates.get(code))
            amount_button = {'text': label, 'callback_data': f'od_invoice_project:{index}'}
            if age:
                amount_button["text"] = label + " · " + age
                amount_button["style"] = style
            project_row.append(amount_button)
        rows.append(project_row)

    session["invoice_project_choices"] = choices
    session.pop("selected_onedrive_project", None)
    session.pop("invoice_project_mode", None)
    legacy.user_data[uid] = session
    legacy.save_user_data()
    if only_outstanding:
        total = report['total'] + sum(provisional.values())
        if provisional:
            total_label = "Total max. des soldes"
        elif missing_contract:
            total_label = "Total des soldes connus"
        else:
            total_label = "Total des soldes"
        rows.insert(0, [{
            "text": f"{total_label} · {amount(total)} HT",
            "style": "success",
            "callback_data": "od_invoice_project:total",
        }])
        balance_label = "Solde vérifié" if provisional else "Reste à recevoir"
        text = ("🧾 Projets à encaisser\n\n"
                f"💰 {balance_label} : {amount(report['total'])}\n"
                f"💵 Avec taxes ≈ {amount(report['tax_included'])}\n"
                f"📁 {len(report['projects'])} projet(s)\n\n"
                "Les soldes ci-dessous sont avant taxes.\n"
                "Touchez un projet pour l’ouvrir.")
        if provisional:
            text += (f"\n\nSolde max, paiements à vérifier inclus : {amount(total)} HT. "
                     f"Les lignes Max concernent {len(provisional)} projet(s) dont les encaissements restent à confirmer.")
        if missing_contract:
            text += f"\n⚠️ {missing_contract} projet(s) hors total : montant du contrat à confirmer."
    else:
        text = "🧾 Nouvelle facture — tous les projets"
    from standalone_invoice_runtime import entry_button
    if only_outstanding:
        rows.append([{"text": "🧾 Nouvelle facture / tous les projets",
                      "callback_data": "od_invoice_project:all"}, entry_button()])
        if not projects:
            text += "\n\nAucun projet non soldé dans le suivi."
    else:
        rows.append([entry_button()])
        if not projects:
            text += "\nAucun projet trouvé dans OneDrive / Projects."
    if len(projects) > 30:
        text += "\n(30 projets les plus récents sont affichés.)"
    legacy.tg(chat_id, text, rows)


def _registered_contract_price(folder):
    """Read the accepted fee by exact project code from the live offer register."""
    project_code = _project_number(folder)
    if not project_code:
        return None
    config = legacy.microsoft_email_config()
    content = legacy.download_onedrive_path(
        legacy.graph_access_token(), config["EMAIL_SENDER"], legacy.ODS_LIST_PATH)
    workbook = openpyxl.load_workbook(io.BytesIO(content), read_only=True, data_only=True)
    try:
        amounts_by_code, _ = _accepted_project_info(workbook, {project_code})
        amounts = amounts_by_code.get(project_code, set())
        if None in amounts:
            raise ValueError("Montant accepté invalide dans List.xlsx")
        if len(amounts) > 1:
            raise ValueError("Plusieurs montants acceptés pour ce projet dans List.xlsx")
        return next(iter(amounts), None)
    finally:
        workbook.close()


def select_onedrive_project(chat_id, uid, choice_id):
    if choice_id == "total":
        return
    if choice_id == "all":
        return show_onedrive_projects_for_invoice(chat_id, uid, only_outstanding=False)
    uid = str(uid)
    session = legacy.user_data.get(uid, {})
    mode, _, selection_key = str(choice_id).partition(":")
    if not selection_key:
        choice = (session.get("invoice_project_choices") or {}).get(str(choice_id))
        if choice:
            key = uuid.uuid4().hex
            session["invoice_project_mode"] = {**choice, "key": key, "choice_id": str(choice_id)}
            for field in ("waiting_invoice_client_field", "waiting_invoice_contract_amount",
                          "payment_pending", "payment_waiting"):
                session.pop(field, None)
            legacy.save_user_data()
            legacy.tg(chat_id, f"📁 {choice['folder']}\n\nQuel type d’opération?", [
                [{"text": "💵 Espèces · comptabilité", "callback_data": f"od_invoice_project:cash:{key}"}],
                [{"text": "🧾 Facture", "callback_data": f"od_invoice_project:invoice:{key}"}],
                [{"text": "💳 Enregistrer un paiement / reçu", "callback_data": f"od_invoice_project:payment:{key}"}],
            ])
            return
    else:
        choice = session.get("invoice_project_mode") or {}
        if choice.get("key") == selection_key and mode in ("cash", "invoice", "payment"):
            session.pop("invoice_project_mode", None)
            legacy.save_user_data()
            if mode == "cash":
                from payment_receipt_runtime import show_project_cash
                show_project_cash(chat_id, uid, choice["folder"], choice.get("client"))
            elif mode == "payment":
                from payment_receipt_runtime import show_invoices
                session["project_folder"] = choice["folder"]
                legacy.user_data[uid] = session
                legacy.save_user_data()
                show_invoices(chat_id, uid)
            else:
                open_project_invoice(chat_id, uid, choice)
            return
    legacy.tg(chat_id, "❌ Sélection expirée. Ouvrez de nouveau Facturation.")


def open_project_invoice(chat_id, uid, choice):
    session = legacy.user_data.get(uid, {})
    folder = choice["folder"]
    ref, record = _find_history_by_project_folder(folder)
    recovered = recover_project_metadata_from_onedrive(folder)
    confirmed_client = confirmed_project_client(folder)
    if record:
        data = legacy.history_data_copy(record.get("data") or {})
        if confirmed_client and legacy.normalize_client_name(data.get("name")).casefold() != confirmed_client.casefold():
            for field in ("name", "civility", "addr", "phone", "email"):
                data.pop(field, None)
        for field, value in recovered.items():
            if value in (None, "", 0):
                continue
            if field == "price" and float(data.get("price") or 0) > 0:
                continue
            data[field] = value
        data["project_folder"] = folder
        data["project_web_url"] = choice.get("web_url") or record.get("project_web_url") or ""
        data["project_created"] = True
        data["selected_offer_ref"] = ref
    else:
        data = {
            **recovered,
            "project_folder": folder,
            "project_web_url": choice.get("web_url") or "",
            "project_created": True,
            "price": float(recovered.get("price") or 0),
        }

    if confirmed_client:
        data["name"] = confirmed_client
    try:
        registered_price = _registered_contract_price(folder)
    except Exception:
        logger.exception("Unable to verify registered contract for %s", folder)
        legacy.tg(chat_id, "❌ Impossible de vérifier le contrat dans List.xlsx. Réessayez la sélection du projet.")
        return
    if registered_price is not None:
        original_price = _contract_amount(data.get("price"))
        if original_price is not None and original_price != registered_price:
            data.setdefault("quoted_price", original_price)
        data["price"] = registered_price

    data["pending_invoice"] = None
    data["waiting_invoice_percentage"] = False
    data["waiting_invoice_amount"] = False
    data["invoice_project_choices"] = session.get("invoice_project_choices") or {}
    data["selected_onedrive_project"] = {
        "choice_id": choice["choice_id"],
        "folder": folder,
        "web_url": choice.get("web_url") or "",
    }
    legacy.user_data[uid] = data
    legacy.save_user_data()

    if _ask_missing_invoice_client_field(chat_id, uid, data):
        return

    if float(data.get("price") or 0) <= 0:
        data["waiting_invoice_contract_amount"] = True
        legacy.user_data[uid] = data
        legacy.save_user_data()
        client_note = f"\nClient détecté : {data['name']}"
        legacy.tg(
            chat_id,
            f"✅ Projet sélectionné : {folder}{client_note}\n\n"
            "💰 Quel est le montant total du contrat avant taxes?\n"
            "Exemple : 5500",
        )
        return

    base.show_invoice_options_multi(chat_id, uid)


_original_handle_update = legacy.handle_update


def handle_update_runtime(data):
    try:
        msg = data.get("message", {})
        cb = data.get("callback_query", {})

        if msg:
            actor_id = msg.get("from", {}).get("id")
            chat_id = msg.get("chat", {}).get("id")
            text = msg.get("text", "")

            if text in ("🧾 Facturation", "🧾 Facturer un projet"):
                if actor_id not in legacy.ALLOWED_USERS:
                    if chat_id:
                        legacy.tg(chat_id, "⛔ Ce bot est privé.")
                    return
                show_onedrive_projects_for_invoice(chat_id, str(actor_id))
                return

            uid = str(actor_id) if actor_id is not None else ""
            session = legacy.user_data.get(uid, {})
            if text and session.get("waiting_invoice_client_field"):
                field = session.get("waiting_invoice_client_field")
                value = text.strip()
                if field == "email":
                    value = legacy.valid_client_email(value)
                    if not value:
                        legacy.tg(chat_id, "❌ Adresse courriel invalide. Veuillez la saisir de nouveau.")
                        return
                if not value:
                    legacy.tg(chat_id, "❌ Cette information ne peut pas être vide.")
                    return
                session[field] = value
                if field == "addr":
                    session.setdefault("project_address", value)
                session.pop("waiting_invoice_client_field", None)
                legacy.user_data[uid] = session
                legacy.save_user_data()
                _continue_invoice_after_client_details(chat_id, uid, session)
                return
            if text and session.get("waiting_invoice_contract_amount"):
                try:
                    amount = float(
                        text.strip().replace("$", "").replace(" ", "").replace(",", "")
                    )
                    if amount <= 0:
                        raise ValueError
                    session["price"] = amount
                    session["waiting_invoice_contract_amount"] = False
                    legacy.user_data[uid] = session
                    legacy.save_user_data()
                    base.show_invoice_options_multi(chat_id, uid)
                except Exception:
                    legacy.tg(chat_id, "❌ Montant invalide. Exemple : 5500")
                return

        if cb:
            cdata = cb.get("data", "")
            if cdata.startswith("od_invoice_project:"):
                actor_id = cb.get("from", {}).get("id")
                chat_id = cb.get("message", {}).get("chat", {}).get("id")
                if actor_id not in legacy.ALLOWED_USERS:
                    if chat_id:
                        legacy.tg(chat_id, "⛔ Ce bot est privé.")
                    return
                try:
                    requests.post(
                        f"https://api.telegram.org/bot{legacy.BOT_TOKEN}/answerCallbackQuery",
                        json={"callback_query_id": cb.get("id")},
                        timeout=3,
                    )
                except Exception:
                    pass
                select_onedrive_project(
                    chat_id,
                    str(actor_id),
                    cdata.split(":", 1)[1],
                )
                return
    except Exception:
        logger.exception("ODS runtime invoice routing failed")

    return _original_handle_update(data)


legacy.handle_update = handle_update_runtime
logger.info("ODS RUNTIME ONEDRIVE INVOICE PROJECT LIST ACTIVE")

# The deployed runtime owns webhook registration. Importing invoice routing
# must not silently replace its URL with ODS_PUBLIC_URL's legacy default.
if __name__ == "__main__" or os.environ.get("ODS_FORCE_WEBHOOK") == "1":
    force_telegram_webhook()
