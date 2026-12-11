# Administrator authentication session contract

The backend accepts administrator JWTs only in `Authorization: Bearer <token>` headers. Access tokens expire after 15 minutes. Refresh tokens are valid for up to seven days from each issue or rotation, bounded by the session's absolute 30-day expiration. The database stores a refresh token's JTI and rotation state, not the bearer token.

## Endpoints

| Endpoint | Credential | Successful JSON response |
| --- | --- | --- |
| `POST /api/auth/login` | JSON `username` and `password` | `message` (string), `access_token` (string), `refresh_token` (string), `access_token_expires_in` (integer seconds, currently 900), `refresh_token_expires_at` (ISO 8601 UTC string), `session_expires_at` (ISO 8601 UTC string), `user` (object) |
| `POST /api/auth/refresh` | Refresh JWT as Bearer token; no request body | `message` (string) and a new `access_token`, `refresh_token`, `access_token_expires_in`, `refresh_token_expires_at`, and `session_expires_at` with the types above |
| `POST /api/auth/logout` | Valid access JWT as Bearer token; no request body | `{"message":"Logged out"}` |
| `POST /api/auth/logout-all` | Valid access JWT as Bearer token; no request body | `message` (string) and `revoked_sessions` (integer) |

The login `user` object contains `user_id` (integer), `username` (string), `full_name` (nullable string), `role_id` (integer), `status` (string), and `role_name` (string). Neither login nor refresh returns a top-level `session_id` or `access_token_expires_at` timestamp. Derive the access expiration from `access_token_expires_in` at receipt, with a clock-skew margin.

Refresh rotation consumes the presented token and issues one successor in the same database transaction. Reusing a consumed refresh token revokes its entire session and returns HTTP 401. A revoked, expired, or unauthorized session cannot use protected REST endpoints or open an administrator Socket.IO connection. Socket.IO authenticates with an access token in its `access_token` connection auth field and does not accept refresh tokens.

`/api/auth/logout` requires an **unexpired** access token. If the token has expired, the endpoint returns HTTP 401 and does not revoke the server session. A desktop sign-out must still clear local credentials and disconnect Socket.IO when server-side logout fails; it must not report successful server revocation in that case. Do not automatically retry a refresh token after an ambiguous network failure: the first request may have rotated it, and replay would revoke the session.
