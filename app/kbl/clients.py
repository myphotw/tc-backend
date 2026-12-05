"""Read the verified KBL public array endpoints without touching common API quotas."""

from datetime import date
from time import sleep

import requests


class KblProviderError(RuntimeError):
    def __init__(self, code: str):
        self.code = code
        super().__init__(code)


class KblClient:
    BASE_URL = "https://api.kbl.or.kr"
    HEADERS = {"Channel": "WEB", "TeamCode": "XX", "Accept": "application/json"}
    TRANSIENT_STATUSES = {500, 502, 503, 504}

    def __init__(self, session=None, *, timeout=(5, 30)):
        self.session = session if session is not None else requests.Session()
        self.timeout = timeout

    def close(self):
        self.session.close()

    def seasons(self):
        return self._get("/season/list")

    def teams(self):
        return self._get("/common/teamList")

    def games(self, starts_on: date, ends_on: date):
        return self._get("/match/list", params={
            "fromDate": starts_on.strftime("%Y%m%d"),
            "toDate": ends_on.strftime("%Y%m%d"),
        })

    def standings(self):
        return self._get("/league/rank/team")

    def _get(self, path, *, params=None):
        # GET only, at most one retry. A 429 is reported immediately: do not
        # ignore Retry-After or keep a manual run retrying a rate-limited API.
        for attempt in range(2):
            try:
                response = self.session.get(
                    self.BASE_URL + path, params=params, headers=self.HEADERS,
                    timeout=self.timeout, allow_redirects=False,
                )
            except (requests.Timeout, requests.ConnectionError) as exc:
                if attempt == 0:
                    sleep(0.5)
                    continue
                code = "PROVIDER_TIMEOUT" if isinstance(exc, requests.Timeout) else "PROVIDER_UNAVAILABLE"
                raise KblProviderError(code) from None
            except requests.RequestException:
                raise KblProviderError("PROVIDER_REQUEST_FAILED") from None

            if response.status_code == 429:
                raise KblProviderError("PROVIDER_RATE_LIMITED")
            if response.status_code in self.TRANSIENT_STATUSES:
                if attempt == 0:
                    sleep(0.5)
                    continue
                raise KblProviderError("PROVIDER_UNAVAILABLE")
            if response.status_code != 200:
                raise KblProviderError(f"PROVIDER_HTTP_{response.status_code}")
            try:
                rows = response.json()
            except ValueError:
                raise KblProviderError("PROVIDER_INVALID_JSON") from None
            if not isinstance(rows, list) or not all(isinstance(row, dict) for row in rows):
                raise KblProviderError("PROVIDER_INVALID_SHAPE")
            return rows
