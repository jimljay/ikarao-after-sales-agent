"""Bound parallel Gmail requests so background backfill leaves room for staff."""
import os


def read_many(client,items,make_request,received):
    size=max(1,min(10,int(os.getenv('MAIL_SYNC_BATCH_SIZE','5'))))
    for start in range(0,len(items),size):
        failures=[]
        def callback(request_id,result,error):
            received(request_id,result,error)
            if error and getattr(getattr(error,'resp',None),'status',None)!=404:failures.append(error)
        batch=client.service.new_batch_http_request(callback=callback)
        for item in items[start:start+size]:batch.add(make_request(item),request_id=item['id'])
        batch.execute()
        if failures:raise failures[0]
