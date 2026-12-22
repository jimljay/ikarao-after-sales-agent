"""Bound parallel Gmail requests so background backfill leaves room for staff."""
from app import gmail_scheduler, gmail_quota
from app.gmail_quota import count_response


def read_many(client,items,make_request,received):
    keys=getattr(client,'_quota_keys',None)
    with gmail_quota.identity(keys if isinstance(keys,dict) else gmail_quota._bound_keys.get()):
        _read_many(client,items,make_request,received)


def _read_many(client,items,make_request,received):
    size=gmail_scheduler.setting('MAIL_SYNC_BATCH_SIZE',2,1,5)
    start=0
    while start<len(items):
        width=1 if gmail_quota.gate_status(gmail_scheduler.operation.get())['probe'] else size
        failures=[]
        refused=[]
        methods={}
        def callback(request_id,result,error):
            # The batch client bypasses individual HttpRequest response callbacks.
            count_response(methods.get(request_id),getattr(getattr(error,'resp',None),'status',0) if error else 200)
            if error:
                refused.append(True)
                if gmail_quota.scope(error):
                    gmail_quota.record(error,gmail_scheduler.operation.get() or 'batch_read')
            try:
                received(request_id,result,error)
            except Exception as callback_error:
                failures.append(callback_error)
            if error and getattr(getattr(error,'resp',None),'status',None)!=404:failures.append(error)
        batch=client.service.new_batch_http_request(callback=callback)
        for item in items[start:start+width]:
            request=make_request(item)
            methods[item['id']]=getattr(request,'methodId',None)
            batch.add(request,request_id=item['id'])
        try:
            with gmail_scheduler.dispatch(list(methods.values()),batch=True) as outcome:
                batch.execute()
                if refused and outcome is not None:outcome['refused']=True
                if failures:
                    raise next((exc for exc in failures if gmail_quota.scope(exc)),failures[0])
        except gmail_quota.SingleProbeRequired:
            size=1
            continue
        start+=width
