import io
import hmac
import os
import logging
from datetime import datetime

import matplotlib
matplotlib.use('Agg')
import matplotlib.pyplot as plt
import openpyxl
import requests
from flask import jsonify, request

import invoice_control_runtime as control

app = control.app
legacy = control.legacy
logger = logging.getLogger(__name__)


def _amount(value):
    if value in (None, ''):
        return 0.0
    if isinstance(value, (int, float)):
        return float(value)
    cleaned = str(value).strip().replace('$', '').replace(' ', '')
    if ',' in cleaned and '.' in cleaned:
        cleaned = cleaned.replace(',', '')
    elif ',' in cleaned:
        cleaned = cleaned.replace(',', '.')
    try:
        return float(cleaned)
    except (TypeError, ValueError):
        return 0.0


def _date(value):
    if isinstance(value, datetime):
        return value
    if hasattr(value, 'year') and hasattr(value, 'month'):
        return datetime(value.year, value.month, getattr(value, 'day', 1))
    text = str(value or '').strip()
    for fmt in ('%Y-%m-%d', '%Y/%m/%d', '%d/%m/%Y', '%m/%d/%Y'):
        try:
            return datetime.strptime(text[:10], fmt)
        except ValueError:
            continue
    return None


def _status(value):
    raw = str(value or 'In process').strip().lower()
    aliases = {
        'accept': 'Accept', 'accepted': 'Accept', 'accepté': 'Accept',
        'in process': 'In process', 'in progress': 'In process',
        'hold': 'Hold', 'on hold': 'Hold',
        'refused': 'Refused', 'rejected': 'Refused',
        'closed': 'Closed', 'close': 'Closed',
    }
    return aliases.get(raw, str(value or 'In process').strip().title())


MONTH_NAMES_FR = {
    1: 'Janvier', 2: 'Février', 3: 'Mars', 4: 'Avril', 5: 'Mai',
    6: 'Juin', 7: 'Juillet', 8: 'Août', 9: 'Septembre',
    10: 'Octobre', 11: 'Novembre', 12: 'Décembre',
}


def _period_bounds(period, now):
    if period == 'previous':
        end = datetime(now.year, now.month, 1)
        start = datetime(now.year - 1, 12, 1) if now.month == 1 else datetime(now.year, now.month - 1, 1)
    elif period == 'year':
        start, end = datetime(now.year, 1, 1), datetime(now.year + 1, 1, 1)
    elif len(str(period)) == 7 and str(period)[4] == '-':
        try:
            year, month = (int(part) for part in str(period).split('-', 1))
            start = datetime(year, month, 1)
            end = datetime(year + 1, 1, 1) if month == 12 else datetime(year, month + 1, 1)
        except (TypeError, ValueError):
            raise ValueError(f'période invalide : {period}')
    else:
        start = datetime(now.year, now.month, 1)
        end = datetime(now.year + 1, 1, 1) if now.month == 12 else datetime(now.year, now.month + 1, 1)
    label = str(start.year) if end.month == 1 and end.year == start.year + 1 and start.month == 1 else f'{MONTH_NAMES_FR[start.month]} {start.year}'
    return start, end, label


def _sheet_headers(ws):
    return {
        str(cell.value or '').strip(): cell.column
        for cell in ws[1] if cell.value is not None
    }


def available_months(workbook):
    """Return every offer month present in List.xlsx, newest first."""
    months = set()
    for ws in workbook.worksheets:
        if not ws.title.lower().startswith('data '):
            continue
        headers = _sheet_headers(ws)
        if 'Date' not in headers or 'Description' not in headers:
            continue
        for row in range(2, ws.max_row + 1):
            description = str(ws.cell(row, headers['Description']).value or '').strip()
            sent_at = _date(ws.cell(row, headers['Date']).value)
            if description and sent_at:
                months.add(f'{sent_at.year:04d}-{sent_at.month:02d}')
    return sorted(months, reverse=True)


def dashboard_metrics(workbook, period='month', marketing=False, now=None, cutoff=None):
    """Aggregate management and source-attribution KPIs from List.xlsx."""
    now = now or datetime.now()
    start, end, label = _period_bounds(period, now)
    if cutoff is not None:
        end = min(end, cutoff)
    sheet_name = f'data {start.year}'
    if sheet_name not in workbook.sheetnames:
        raise RuntimeError(f'onglet {sheet_name} introuvable dans List.xlsx')
    ws = workbook[sheet_name]
    headers = _sheet_headers(ws)
    required = ('Description', 'Price($)', 'Date', 'Status', 'Accepted Price', 'Source')
    missing = [name for name in required if name not in headers]
    if missing:
        raise RuntimeError('colonnes manquantes dans List.xlsx : ' + ', '.join(missing))

    rows = []
    for row in range(2, ws.max_row + 1):
        description = str(ws.cell(row, headers['Description']).value or '').strip()
        sent_at = _date(ws.cell(row, headers['Date']).value)
        if not description or not sent_at or not (start <= sent_at < end):
            continue
        status = _status(ws.cell(row, headers['Status']).value)
        price = _amount(ws.cell(row, headers['Price($)']).value)
        accepted_price = _amount(ws.cell(row, headers['Accepted Price']).value)
        if status == 'Accept' and accepted_price <= 0:
            accepted_price = price
        rows.append({
            'date': sent_at, 'status': status, 'price': price,
            'accepted_price': accepted_price,
            'source': str(ws.cell(row, headers['Source']).value or 'Non indiqué').strip() or 'Non indiqué',
        })

    statuses = {name: 0 for name in ('Accept', 'In process', 'Hold', 'Refused', 'Closed')}
    sources = {}
    for item in rows:
        statuses[item['status']] = statuses.get(item['status'], 0) + 1
        source = sources.setdefault(item['source'], {
            'offers': 0, 'accepted': 0, 'quoted': 0.0, 'revenue': 0.0,
        })
        source['offers'] += 1
        source['quoted'] += item['price']
        if item['status'] == 'Accept':
            source['accepted'] += 1
            source['revenue'] += item['accepted_price']

    total = len(rows)
    accepted = statuses.get('Accept', 0)
    stale = [item for item in rows if item['status'] == 'In process' and (now - item['date']).days >= 14]
    return {
        'period_label': label, 'marketing': marketing, 'offers': total,
        'quoted': sum(item['price'] for item in rows), 'accepted': accepted,
        'revenue': sum(item['accepted_price'] for item in rows if item['status'] == 'Accept'),
        'conversion': accepted / total if total else 0.0, 'statuses': statuses,
        'stale_count': len(stale), 'stale_value': sum(item['price'] for item in stale),
        'sources': sorted(
            sources.items(),
            key=lambda entry: (entry[1]['revenue'], entry[1]['accepted'], entry[1]['offers']),
            reverse=True,
        ),
    }


def _money(value):
    return f"{value:,.0f} $".replace(',', ' ')


def format_dashboard(metrics):
    title = '📣 Marketing' if metrics['marketing'] else '📊 Tableau de bord'
    text = [
        f"{title} — {metrics['period_label']}", '',
        f"📝 Offres : {metrics['offers']}  |  {_money(metrics['quoted'])}",
        f"✅ Acceptées : {metrics['accepted']}  |  {_money(metrics['revenue'])}",
        f"🎯 Taux de conversion : {metrics['conversion']:.1%}",
        f"🔄 Pipeline : {metrics['statuses'].get('In process', 0)} en cours  |  {metrics['statuses'].get('Hold', 0)} en attente",
        f"❌ Perdues : {metrics['statuses'].get('Refused', 0)} refusées  |  {metrics['statuses'].get('Closed', 0)} fermées",
        f"⏰ Relances +14 jours : {metrics['stale_count']}  |  {_money(metrics['stale_value'])}",
    ]
    if metrics['sources']:
        text.extend(['', '📣 Performance par source :'])
        for name, source in metrics['sources'][:10 if metrics['marketing'] else 5]:
            rate = source['accepted'] / source['offers'] if source['offers'] else 0
            text.append(
                f"• {name}: {source['offers']} offres | {source['accepted']} acceptées"
                f" | {rate:.0%} | {_money(source['revenue'])}"
            )
    else:
        text.extend(['', 'Aucune offre pour cette période.'])
    if metrics['marketing']:
        text.extend(['', 'ℹ️ Attribution basée sur la colonne Source de List.xlsx.'])
    return '\n'.join(text)


def dashboard_buttons(marketing=False, period='month'):
    view = 'marketing' if marketing else 'summary'
    alternate_view = 'summary' if marketing else 'marketing'
    alternate_label = '📊 Synthèse' if marketing else '📣 Marketing'
    return [
        [
            {'text': '📅 Ce mois', 'callback_data': f'ods_dashboard:{view}:month'},
            {'text': '◀️ Mois précédent', 'callback_data': f'ods_dashboard:{view}:previous'},
        ],
        [
            {'text': '🗓 Choisir un mois', 'callback_data': f'ods_dashboard_months:{view}:0'},
            {'text': '🗓 Année', 'callback_data': f'ods_dashboard:{view}:year'},
        ],
        [
            {'text': '📈 Graphique', 'callback_data': f'ods_dashboard_chart:{view}:{period}'},
            {'text': alternate_label, 'callback_data': f'ods_dashboard:{alternate_view}:{period}'},
        ],
        [
            {'text': '📊 12 mois · Nombre', 'callback_data': f'ods_dashboard_chart:counts:{period}'},
            {'text': '💰 12 mois · CAD', 'callback_data': f'ods_dashboard_chart:amounts:{period}'},
        ],
    ]


def _load_workbook():
    config = legacy.microsoft_email_config()
    token = legacy.graph_access_token()
    return openpyxl.load_workbook(io.BytesIO(legacy.download_onedrive_path(
        token, config['EMAIL_SENDER'], legacy.ODS_LIST_PATH,
    )), data_only=True)


def month_picker_buttons(months, view='summary', page=0, page_size=12):
    total_pages = max(1, (len(months) + page_size - 1) // page_size)
    page = max(0, min(page, total_pages - 1))
    selected = months[page * page_size:(page + 1) * page_size]
    rows = []
    for index in range(0, len(selected), 2):
        row = []
        for key in selected[index:index + 2]:
            year, month = (int(part) for part in key.split('-'))
            row.append({
                'text': f'{MONTH_NAMES_FR[month]} {year}',
                'callback_data': f'ods_dashboard:{view}:{key}',
            })
        rows.append(row)
    navigation = []
    if page > 0:
        navigation.append({'text': '⬅️ Plus récent', 'callback_data': f'ods_dashboard_months:{view}:{page - 1}'})
    if page + 1 < total_pages:
        navigation.append({'text': 'Plus ancien ➡️', 'callback_data': f'ods_dashboard_months:{view}:{page + 1}'})
    if navigation:
        rows.append(navigation)
    rows.append([{'text': '↩️ Tableau de bord', 'callback_data': f'ods_dashboard:{view}:month'}])
    return rows, page, total_pages


def show_month_picker(chat_id, marketing=False, page=0):
    try:
        workbook = _load_workbook()
        months = available_months(workbook)
        if not months:
            legacy.tg(chat_id, 'Aucun mois disponible dans List.xlsx.')
            return
        view = 'marketing' if marketing else 'summary'
        buttons, page, total_pages = month_picker_buttons(months, view, page)
        legacy.tg(
            chat_id,
            f'🗓 Choisissez un mois — page {page + 1}/{total_pages}',
            buttons,
        )
    except Exception as exc:
        logger.exception('ODS month picker failed')
        legacy.tg(chat_id, f'❌ Liste des mois indisponible : {exc}')


def dashboard_chart(metrics, previous=None):
    """Portrait PNG. Each report uses its own drawing context."""
    from PIL import Image, ImageDraw, ImageFont
    from functools import lru_cache

    m = metrics
    ink, muted, green, mint = '#102942', '#506780', '#00796C', '#54E6C1'
    white, track = '#FFFFFF', '#E5EDF4'
    n, won, value = m['offers'], m['accepted'], m['revenue']
    marketing = m['marketing']
    rows = m['sources'][:8] if marketing else [
        (label, m['statuses'].get(key, 0), color)
        for key, label, color in zip(
            ('Accept','In process','Hold','Refused','Closed'),
            ('Acceptées','En cours','En attente','Refusées','Fermées'),
            (green,'#3675E5','#E9AB38','#DF5B62','#74889F'))]
    if not marketing:
        other = n - sum(r[1] for r in rows)
        if other:
            rows.append(('Autres', other, muted))
    step = 92 if marketing else 75
    bottom = 850 + step * max(1, len(rows))
    image = Image.new('RGB', (1080, bottom + 214), '#F1F5F9')
    d = ImageDraw.Draw(image)

    @lru_cache(None)
    def font(size, bold):
        name = 'DejaVuSans-Bold.ttf' if bold else 'DejaVuSans.ttf'
        return ImageFont.truetype(os.path.join(matplotlib.get_data_path(), 'fonts', 'ttf', name), size)

    def label(x, y, s, size=34, color=ink, bold=False, right=False, width=950):
        s = str(s)
        while size > 28 and font(size,bold).getlength(s) > width:
            size -= 1
        face = font(size,bold)
        if face.getlength(s) > width:
            s = s[:80]
            while s and face.getlength(s + '…') > width:
                s = s[:-1]
            s += '…'
        d.text((x,y),s,font=face,fill=color,anchor='rm' if right else 'lm')

    def pct(a,b):
        return f'{100*a/b:.1f} %'.replace('.', ',') if b else '—'

    def bar(x,y,w,f,color):
        d.rounded_rectangle((x,y,x+w,y+18),9,track)
        length = int(w * min(1,max(0,f)))
        if length:
            d.rounded_rectangle((x,y,x+length,y+18),min(9,length//2),color)

    d.rectangle((0,0,1080,324),ink)
    label(54,54,'METRA   /   MARKETING' if marketing else 'METRA   /   OFFRES',33,mint,True)
    label(1026,54,m['period_label'],36,white,True,True,470)
    label(54,128,'Montant accepté',35,white)
    label(54,211,_money(value),78,white,True,width=590)
    label(1026,128,'Taux d’acceptation',34,white,False,True)
    label(1026,211,pct(won,n),67,mint,True,True,370)
    d.rounded_rectangle((32,282,1048,660),28,white)
    for x,title,v in [
        (62,'Offres acceptées',f'{won} / {n}'),
        (405,'Total proposé',_money(m['quoted'])),
        (745,'Moy. acceptée',_money(value/won) if won else '—')]:
        label(x,340,title,32,muted,width=285)
        label(x,397,v,43,ink,True,width=277)
    label(62,480,'Montant accepté / total proposé',34)
    label(1015,480,pct(value,m['quoted']),36,green,True,True,width=320)
    bar(62,520,953,value/m['quoted'] if m['quoted'] else 0,green)
    if previous and previous['offers']:
        delta = value - previous['revenue']
        label(62,598,'Accepté · ' + previous['period_label'].replace('date du ', 'au ') + ' · ' + _money(previous['revenue']),32,muted,width=625)
        label(1015,598,('+' if delta>0 else '') + _money(delta),36,green if delta>=0 else '#B43A4A',True,True,310)
    else:
        label(62,598,'Comparaison indisponible pour la période précédente',31,muted)

    d.rounded_rectangle((32,690,1048,bottom),28,white)
    label(62,746,'Sources par montant accepté' if marketing else 'Répartition des offres',43,ink,True)
    if marketing:
        label(62,807,'Source',30,muted)
        for x,title in [(550,'Gagnées / total'),(743,'Taux'),(1015,'Accepté')]:
            label(x,807,title,28,muted,False,True)
        for i,(name,item) in enumerate(rows):
            y = 865 + step*i
            label(62,y,name,33,ink,True,width=275)
            label(550,y,f"{item['accepted']} / {item['offers']}",33,ink,False,True,190)
            label(743,y,pct(item['accepted'],item['offers']),31,muted,False,True,180)
            label(1015,y,_money(item['revenue']),34,green,True,True,255)
            bar(62,y+30,953,item['revenue']/value if value else 0,green)
        if not rows:
            label(62,875,'Aucune offre sur cette période',33,muted)
        missing = sum(v['offers'] for k,v in m['sources'] if k == 'Non indiqué')
        title = f'Source non indiquée · {missing} / {n}'
        note = f'Sources affichées · {len(rows)} / {len(m["sources"])}'
    else:
        label(62,807,'Statut',30,muted)
        label(1015,807,'Nombre     /     Part',30,muted,False,True)
        for i,(name,count,color) in enumerate(rows):
            y = 866 + step*i
            label(62,y,name,35)
            bar(300,y-9,420,count/n if n else 0,color)
            label(835,y,count,37,ink,True,True,105)
            label(1015,y,pct(count,n),31,muted,False,True,165)
        title = f"Suivi · {m['stale_count']} en cours depuis 14 j ou plus"
        note = 'Montant proposé pour ces offres   ' + _money(m['stale_value'])
    label(55,bottom+58,title,35,ink,True)
    label(55,bottom+112,note,33,green,True)
    label(55,bottom+173,'CAD   /   Offres regroupées par date d’envoi',28,muted)
    output = io.BytesIO()
    image.save(output,'PNG')
    output.seek(0)
    return output


def _chart_for_period(workbook, period, marketing, now):
    from datetime import timedelta
    metrics = dashboard_metrics(workbook, period, marketing, now, datetime(now.year,now.month,now.day)+timedelta(days=1))
    start, end, _ = _period_bounds(period, now)
    prior = None
    if period == 'year':
        prior_date = datetime(start.year-1,1,1)
        key = 'year'
    else:
        prior_date = start - timedelta(days=1)
        key = prior_date.strftime('%Y-%m')
    if start <= now and f'data {prior_date.year}' in workbook.sheetnames:
        try:
            cutoff = None
            if now < end:
                from calendar import monthrange
                month = now.month if key == 'year' else prior_date.month
                day = min(now.day, monthrange(prior_date.year,month)[1])
                cutoff = datetime(prior_date.year,month,day) + timedelta(days=1)
            prior = dashboard_metrics(workbook,key,marketing,prior_date,cutoff)
            if cutoff:
                prior['period_label'] = 'date du ' + (cutoff-timedelta(days=1)).strftime('%d/%m/%Y')
        except RuntimeError:
            logger.warning('Missing columns for previous period')
    return metrics, dashboard_chart(metrics,prior)


def _monthly_events(workbook, year, now, amounts=False):
    months = [[0, 0] for _ in range(12)]
    missing = 0
    found = False
    for ws in workbook.worksheets:
        if not (ws.title.lower().startswith('data ') and ws.title[5:].strip().isdigit()):
            continue
        headers = _sheet_headers(ws)
        if not {'Description','Date','Status'} <= headers.keys():
            continue
        found = True
        for row in ws.iter_rows(min_row=2, values_only=True):
            def get(key):
                return row[headers[key]-1] if key in headers else None
            if not str(get('Description') or '').strip():
                continue
            sent = _date(get('Date'))
            price = _amount(get('Price($)'))
            if sent and sent.year == year and sent.date() <= now.date():
                months[sent.month-1][0] += price if amounts else 1
            if _status(get('Status')) != 'Accept':
                continue
            accepted = _date(get('Date of acceptation'))
            if not accepted:
                if not sent or sent.year <= year:
                    missing += 1
            elif accepted.year == year and accepted.date() <= now.date():
                value = _amount(get('Accepted Price'))
                months[accepted.month-1][1] += (value if value > 0 else price) if amounts else 1
    if not found:
        raise RuntimeError('Aucune feuille de données compatible')
    return months, missing


def _monthly_chart(workbook, period, amounts, now):
    from PIL import Image, ImageDraw, ImageFont
    year = _period_bounds(period,now)[0].year
    months, missing = _monthly_events(workbook,year,now,amounts)
    ink, blue, teal = '#102942','#3974DB','#008870'
    image = Image.new('RGB',(1080,1580),'white')
    d = ImageDraw.Draw(image)
    def label(x,y,text,size,color=ink,right=False,width=950):
        path = os.path.join(matplotlib.get_data_path(),'fonts','ttf','DejaVuSans-Bold.ttf')
        while True:
            font = ImageFont.truetype(path,size)
            if font.getlength(str(text)) <= width or size <= 16:
                break
            size -= 1
        d.text((x,y),str(text),font=font,anchor='rm' if right else 'lm',fill=color)
    unit = 'Montants en CAD' if amounts else 'Nombre d’offres'
    fmt = _money if amounts else str
    d.rectangle((0,0,1080,236),ink)
    label(48,55,'METRA   /   ' + unit,40,'white')
    label(1032,55,year,46,'white',True)
    for j,(name,color) in enumerate([('Envoyées','#94BFFF'),('Acceptées','#5FE5C3')]):
        x = 48 + 520*j
        label(x,125,name,33,color)
        label(x,185,fmt(sum(pair[j] for pair in months)),53,'white',width=460)
        label(775+j*260,286,name,32,[blue,teal][j],True)
    label(48,286,'Mois',32)
    peak = max(1,max(map(max,months)))
    for i,pair in enumerate(months):
        y = 373 + i*91
        future = (year,i+1) > (now.year,now.month)
        current = (year,i+1) == (now.year,now.month)
        if current or i%2==0:
            d.rectangle((0,y-45,1080,y+45),'#DFF6EF' if current else '#F2F6FB')
        label(45,y,'Janv Févr Mars Avr Mai Juin Juil Août Sept Oct Nov Déc'.split()[i] + ('*' if current else ''),35,'#8899AA' if future else ink)
        for j,color in enumerate([blue,teal]):
            label(775+j*260,y,'—' if future else fmt(pair[j]),38,color,True,245)
            length = round(360*pair[j]/peak)
            top = y-26+j*31
            if length>0:
                d.rounded_rectangle((165,top,165+length,top+21),min(length//2,8),color)
    label(45,1462,'Chaque offre est comptée à sa date d’envoi et, si acceptée,',29)
    label(45,1505,'à sa date d’acceptation.  * Mois en cours.',29)
    if missing:
        label(45,1550,f'Acceptations sans date exclues (historique) : {missing}',27,'#A14914')
    out = io.BytesIO()
    image.save(out,'PNG')
    out.seek(0)
    return {'period_label':f'{unit} · {year}'},out


def show_dashboard_chart(chat_id, period='month', marketing=False, mode=None):
    try:
        if mode in ("counts","amounts"):
            metrics, image = _monthly_chart(_load_workbook(), period, mode == "amounts", datetime.now())
        else:
            metrics, image = _chart_for_period(_load_workbook(), period, marketing, datetime.now())
        response = requests.post(
            f'https://api.telegram.org/bot{legacy.BOT_TOKEN}/sendPhoto',
            data={'chat_id': chat_id, 'caption': f"📈 {metrics['period_label']}"},
            files={'photo': ('tableau-de-bord.png', image.getvalue(), 'image/png')},
            timeout=60,
        )
        response.raise_for_status()
    except Exception as exc:
        logger.exception('ODS dashboard chart failed')
        legacy.tg(chat_id, f'❌ Graphique indisponible : {exc}')


def show_dashboard(chat_id, period='month', marketing=False):
    try:
        workbook = _load_workbook()
        metrics = dashboard_metrics(workbook, period, marketing)
        legacy.tg(chat_id, format_dashboard(metrics), dashboard_buttons(marketing, period))
    except Exception as exc:
        logger.exception('ODS dashboard generation failed')
        legacy.tg(chat_id, f"❌ Tableau de bord indisponible : {exc}")


_previous_handle_update = legacy.handle_update


def _answer_callback(cb):
    try:
        requests.post(
            f'https://api.telegram.org/bot{legacy.BOT_TOKEN}/answerCallbackQuery',
            json={'callback_query_id': cb.get('id')}, timeout=3,
        )
    except Exception:
        pass


def handle_update_dashboard(data):
    msg = data.get('message') or {}
    cb = data.get('callback_query') or {}
    actor_id = (cb.get('from') or msg.get('from') or {}).get('id')
    chat_id = ((cb.get('message') or {}).get('chat') or {}).get('id') if cb else (msg.get('chat') or {}).get('id')
    if msg and str(msg.get('text') or '').strip() == '📊 Tableau de bord':
        if actor_id not in legacy.ALLOWED_USERS:
            legacy.tg(chat_id, '⛔ Ce bot est privé.')
            return
        legacy.executor.submit(show_dashboard, chat_id, 'month', False)
        return
    cdata = str(cb.get('data') or '')
    if cdata.startswith('ods_dashboard_months:'):
        if actor_id not in legacy.ALLOWED_USERS:
            legacy.tg(chat_id, '⛔ Ce bot est privé.')
            return
        _answer_callback(cb)
        _, view, page = cdata.split(':', 2)
        try:
            page = int(page)
        except ValueError:
            page = 0
        legacy.executor.submit(show_month_picker, chat_id, view == 'marketing', page)
        return
    if cdata.startswith('ods_dashboard_chart:'):
        if actor_id not in legacy.ALLOWED_USERS:
            legacy.tg(chat_id, '⛔ Ce bot est privé.')
            return
        _answer_callback(cb)
        _, view, period = cdata.split(':', 2)
        legacy.executor.submit(show_dashboard_chart, chat_id, period, view == 'marketing', view)
        return
    if cdata.startswith('ods_dashboard:'):
        if actor_id not in legacy.ALLOWED_USERS:
            legacy.tg(chat_id, '⛔ Ce bot est privé.')
            return
        _answer_callback(cb)
        _, view, period = cdata.split(':', 2)
        legacy.executor.submit(show_dashboard, chat_id, period, view == 'marketing')
        return
    return _previous_handle_update(data)


legacy.handle_update = handle_update_dashboard
logger.info('ODS MANAGEMENT AND MARKETING DASHBOARD ACTIVE')


@app.get('/router/company-metrics')
def router_company_metrics():
    """Private YTD offer and conversion KPIs for the CEO dashboard."""
    secret = os.environ.get('ROUTER_SHARED_SECRET', '').strip()
    supplied = request.headers.get('X-Router-Secret', '')
    if not secret or not hmac.compare_digest(supplied, secret):
        return jsonify({'ok': False, 'error': 'forbidden'}), 403
    try:
        workbook = _load_workbook()
        metrics = dashboard_metrics(workbook, 'year', False)
        current_year = datetime.now().year
        sales_monthly = []
        for month in range(1, 13):
            key = f'{current_year:04d}-{month:02d}'
            item = dashboard_metrics(workbook, key, False)
            sales_monthly.append({
                'month': key,
                'offers': int(item.get('offers') or 0),
                'quoted': round(float(item.get('quoted') or 0), 2),
                'accepted_projects': int(item.get('accepted') or 0),
                'contracted': round(float(item.get('revenue') or 0), 2),
            })
        return jsonify({
            'ok': True,
            'period': 'year',
            'period_label': metrics.get('period_label'),
            'offers': metrics.get('offers', 0),
            'quoted': round(float(metrics.get('quoted') or 0), 2),
            'accepted_projects': metrics.get('accepted', 0),
            'contracted': round(float(metrics.get('revenue') or 0), 2),
            'conversion_rate': round(float(metrics.get('conversion') or 0), 4),
            'pipeline': (metrics.get('statuses') or {}).get('In process', 0),
            'on_hold': (metrics.get('statuses') or {}).get('Hold', 0),
            'refused': (metrics.get('statuses') or {}).get('Refused', 0),
            'closed': (metrics.get('statuses') or {}).get('Closed', 0),
            'sales_monthly': sales_monthly,
        })
    except Exception as exc:
        logger.exception('CEO company metrics failed')
        return jsonify({'ok': False, 'error': 'metrics_unavailable', 'detail': str(exc)[:180]}), 503
