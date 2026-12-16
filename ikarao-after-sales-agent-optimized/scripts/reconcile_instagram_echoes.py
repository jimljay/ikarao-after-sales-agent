"""Verify the outbound presentation of one IG thread; no message writes or sends."""
import argparse
import time
from app import social_inbox as si
from app.instagram_outbound_history import PREFIX, candidates, reconcile


def run(tid, apply=False):
    from app.instagram_outbound_history import confirmed_receipts, verify_accounted_history
    thread=si.get_thread(tid)
    if thread.get('channel')!='instagram':
        raise ValueError('wrong_channel')
    store=si.db()
    rows=si.query_rows(store,['social-messages:'+tid],'history',PREFIX+1,0)
    plans=candidates(rows,time.time()*1000)
    proofs=(reconcile(store,thread,plans,force=True) if apply else
            verify_accounted_history(store,thread,plans,confirmed_receipts(store,tid)) if plans else {})
    return {'candidate_groups':len(plans),'verified_groups':len(proofs),
            'echo_rows_in_verified_groups':sum(len(plans[m]['echo']) for m in proofs)}


if __name__=='__main__':
    parser=argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--thread-id',required=True)
    parser.add_argument('--apply',action='store_true')
    args=parser.parse_args()
    print(run(args.thread_id,args.apply))
