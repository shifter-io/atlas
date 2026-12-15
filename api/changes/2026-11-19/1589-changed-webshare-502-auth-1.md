- changed (values only, no shape change): a gateway 502 that says the network's own
  authentication service failed (webshare's `X-Webshare-Reason: internal_error_auth_*`, the
  grammar's `[testing] gateway_auth`) is the new error category `gateway_auth` in every
  `error_categories` (before: `http_status`, or `proxy_connect` when it answered the tunnel
  request). It stays a failure in every success rate, and it is no longer read as "no exits":
  a pulse answered only with it is judged (it can open an outage), and it never makes a country
  low availability. Answered to the tunnel request, it no longer counts as refused in
  `networkBlocked`. Only answers measured after the release: the calculator id does not change
  and nothing is recounted (`api/FIELDS.md`, "Network-blocked targets"; WEBSHARE-502-AUTH-1).
