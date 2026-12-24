"""Project verified Lingxing facts into the current mail's existing device fields."""
import hashlib
import json
import re

from app.purchase_channels import categories


DEVICE_REFERENCE = re.compile(
    r"(?i)\b(?:machine|device|speaker|microphone|battery|screen|serial number|"
    r"won['’]t (?:turn on|start|charge)|stopped working|kein ton|gerät|akku|"
    r"appareil|enceinte|pantalla|altavoz|bater[ií]a)\b|机器|设备|音箱|麦克风|开不了机|无法充电"
)


def order_key(value):
    return str(value or '').strip().lstrip('#').upper()


def verified_orders(rows, hints, email, decisions, kb):
    """Keep only complete, exact same-store results from the order lookup."""
    from app.customer_erp import safe_order

    grouped = {}
    for row in rows:
        if not isinstance(row, dict):
            continue
        key = order_key(row.get('platform_order_no'))
        if key in hints:
            grouped.setdefault(key, []).append(row)

    verified = {}
    for key, matches in grouped.items():
        identities = {(str(row.get('platform') or '').strip().casefold(),
                       str(row.get('_match', {}).get('store_id') or '').strip()) for row in matches}
        if len(identities) != 1 or not all(
                key in {order_key(n) for n in row.get('_profile_order_numbers', [])} for row in matches):
            continue
        platform, store_id = next(iter(identities))
        channel = categories(platform)
        if not re.fullmatch(r'[\w -]{1,64}',platform) or not re.fullmatch(r'[A-Za-z0-9_.-]{1,128}',store_id):
            continue
        order_ids = {safe_order(row)['id'] for row in matches}
        if len(order_ids) != 1:
            continue
        identifier = next(iter(order_ids))
        decision = decisions.get(identifier, {}).get('decision')
        if decision == 'reject' or (decision != 'confirm' and not all(
                set(row.get('_profile_buyer_emails', [])) == {email}
                for row in matches)):
            continue

        by_row = [order_items(row, key) for row in matches]
        items = [item for group in by_row for item in group] if all(by_row) else []
        lines = archive_items(items,kb)
        models = {line['model'] for line in lines}
        model = next(iter(models)) if len(models) == 1 else ''
        known_groups = [
            [order_key(value) for value in group]
            for row in matches for group in row.get('_profile_order_groups', [])
            if key in {order_key(value) for value in group}
        ]
        aliases=set.intersection(*(set(group) for group in known_groups)) if known_groups else {key}
        canonical=max(aliases,key=lambda name:(name.isdecimal(),len(name),name)) if aliases else key
        related_links={safe_order({**row,'platform_order_no':alias})['id'] for row in matches for alias in aliases}
        verified[key] = {'channel':channel,'model':model,'link_id':identifier,'link_ids':sorted(related_links),'platform':platform,
                         'store_id':store_id,'canonical':canonical,'aliases':sorted(aliases),
                         'items':lines}
        serial = fulfilled_serial(matches, items, key, store_id)
        if serial:
            verified[key]['ship_serial'] = serial
            verified[key]['serial_number'] = serial
    return verified


def order_items(row, key):
    """A merged order's unlinked lines cannot identify the customer's product."""
    groups = [{order_key(value) for value in group} for group in row.get('_profile_order_groups', [])]
    matching = [group for group in groups if key in group]
    if len(matching) != 1:
        return []
    result = []
    store_id = str(row.get('_match', {}).get('store_id') or '')
    for line in row.get('items', []):
        if not isinstance(line, dict) or line.get('_profile_store_id') not in {None,'',store_id}:
            return []
        numbers = {order_key(value) for value in line.get('_profile_order_numbers', [])}
        if not numbers and len(groups) == 1:
            result.append(line)
            continue
        owners = [group for group in groups if numbers & group]
        if len(owners) != 1 or not numbers <= owners[0]:
            return []
        if owners[0] is matching[0]:
            result.append(line)
    return result


def line_model(line, kb):
    from app.customer_erp import product_mapping
    from app.customer_inquiry import catalog_model
    from app.product_knowledge import accessory_name

    mapped = product_mapping(line, kb)
    if mapped.get('status') == 'matched' and not accessory_name(mapped['model']):
        return mapped['model']
    # An explicit whole catalog label identifies a family without choosing a revision.
    names = {str(line.get(key) or '').strip() for key in ('product_name','title')} - {''}
    labels = {catalog_model(name) for name in names if not accessory_name(name)}
    return next(iter(labels)) if len(labels) == 1 and len(names) == 1 else ''


def archive_items(items, kb):
    result=[]
    for item in items:
        sku=str(item.get('_profile_local_sku') or item.get('sku') or item.get('seller_sku') or '')
        quantity=str(item.get('quantity') or '')
        value={'sku':sku if re.fullmatch(r'[A-Za-z0-9_.-]{1,80}',sku) else '',
               'quantity':int(quantity) if re.fullmatch(r'[0-9]{1,6}',quantity) else None,
               'model':line_model(item,kb)}
        result.append(value)
    return sorted(result,key=lambda item:(item['sku'],item['model'],item['quantity'] or 0))


def fulfilled_serial(rows, items, key, store_id):
    """An order-level SN is insufficient. Require one dispatched unit and the same order line."""
    from app.company_device_lookup import queryable_serial

    if len(rows) != 1 or len(items) != 1 or str(items[0].get('quantity')) != '1':
        return ''
    line = items[0]
    line_id = line.get('_profile_line_id')
    sku = line.get('_profile_local_sku')
    # This is an internal fulfillment-reader contract, not an alias for
    # Lingxing's order-level sn. Current production adapters never populate it.
    units = rows[0].get('_verified_outbound_units', [])
    if not line_id or not sku or len(units) != 1:
        return ''
    unit = units[0]
    if not isinstance(unit, dict):
        return ''
    serial = unit.get('serial_number') or ''
    if (unit.get('status') != 'shipped' or order_key(unit.get('order_number')) != key
            or unit.get('store_id') != store_id or unit.get('order_line_id') != line_id
            or unit.get('sku') != sku or not unit.get('outbound_id') or not unit.get('outbound_line_id')
            or not isinstance(serial, str) or not queryable_serial(serial)):
        return ''
    return serial


def applied(store, view, email, inquiry, profile, summary, ambiguous, sources):
    """Use only the current consultation's saved order, and fill gaps without persisting profile edits."""
    from app.customer_erp import store as erp_store
    from app.erp_order_archive import OrderArchive
    from app.customer_inquiry import _has_device_swap, clean, presales_inquiry
    from app.customer_profiles import scoped_view
    from app import main, sn_device

    thread = view['thread_id']
    mid = inquiry.get('latest_message_id')
    order_source = sources.get('order_number', {})
    order = order_key(summary.get('order_number'))
    if (not order or not mid or order_source.get('thread_id') != thread or order_source.get('message_id') != mid
            or order_source.get('method') not in {'customer_mail','customer_subject','manual','forwarded_receipt'}
            or 'order_number' in ambiguous or inquiry.get('sn_conflict')):
        return
    turns = scoped_view(view, email, store.mailbox)['turns']
    if not turns or turns[-1].get('id') != mid or presales_inquiry(turns[-1]):
        return
    if _has_device_swap(clean(turns[-1].get('body',''))):
        return
    settings = main.get_settings()
    authority = authorization_scope(settings)
    if not authority:
        return
    cache = erp_store(settings)
    if cache.mailbox != store.mailbox:
        return
    saved = OrderArchive(cache,email).read(order)
    if not saved:
        return
    deleted=store.customer(email).get('deleted_erp_links', [])
    if set(saved['link_ids']) & set(deleted):
        return
    decisions=cache.decisions(email)
    if any(decisions.get(link,{}).get('decision')=='reject' for link in saved['link_ids']):
        return
    if summary.get('channel') and saved.get('channel') not in categories(summary['channel']).split('、'):
        return

    existing_model = summary.get('product')
    model, serial = '', ''
    if existing_model or DEVICE_REFERENCE.search(clean(turns[-1].get('body',''))):
        model = saved.get('model')
        serial = saved.get('ship_serial')
    source = {'method':'lingxing_readonly','thread_id':thread,'message_id':mid,'date':saved['saved_at']}
    if existing_model and model and not sn_device.compatible(existing_model, model):
        return
    if serial and existing_model:
        clues = sn_device.hints(serial, mid, 'lingxing_readonly', serial_field=True)
        if clues and not sn_device.compatible(existing_model, clues[0]['model']):
            serial = ''
    for field,value in [('channel',saved.get('channel')),('product',model),('serial_number',serial)]:
        manual = profile.get('sources', {}).get(field, {})
        if (not value or summary.get(field) or field in ambiguous
                or (manual.get('method') == 'manual' and manual.get('thread_id') == thread)
                or field == 'product' and inquiry.get('manual')
                or field == 'serial_number' and inquiry.get('sn_manual')):
            continue
        summary[field] = value
        sources[field] = source


def authorization_scope(settings):
    if settings.lingxing_mode == 'mcp' and settings.lingxing_mcp_url and settings.lingxing_mcp_key:
        identity = ('mcp',settings.lingxing_mcp_url,settings.lingxing_mcp_key,settings.lingxing_mcp_auth_header)
    elif settings.lingxing_mode == 'openapi' and settings.lingxing_app_id and settings.lingxing_app_secret:
        identity = ('openapi',settings.lingxing_base_url,settings.lingxing_app_id,settings.lingxing_app_secret)
    else:
        return ''
    return hashlib.sha256(json.dumps(identity).encode()).hexdigest()
