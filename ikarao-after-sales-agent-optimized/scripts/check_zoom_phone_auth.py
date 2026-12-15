"""Use the same grant as playback and print only the outcome, with no call or recording request."""
from pathlib import Path
import sys
import httpx
from fastapi import HTTPException

sys.path.insert(0,str(Path(__file__).resolve().parents[1]))
from app.zoom_phone_media import token

def main():
    with httpx.HTTPTransport(trust_env=False,retries=0) as transport:
        try:
            token(transport)
        except HTTPException as exc:
            print(exc.detail)
            return 1
        except (httpx.HTTPError,ValueError):
            print('Zoom 授权暂时不可用。')
            return 1
    print('authorized_phone_event_scopes_present')
    return 0

if __name__=='__main__':
    sys.exit(main())
