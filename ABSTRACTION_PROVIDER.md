# Abstraction providers

An abstraction provider keeps abstractions on a server. Human downloads these abstractions through abstraction links. A provider can also run an abstraction. Then the human web editor shows the abstraction in an iframe.

This document gives the rules that a provider must obey. The words "must" and "must not" show a rule. The words "can" and "optional" show a choice.

## Version 0.0.1

This document is version 0.0.1 of the provider rules. Set the `version` field of `manifest.json` to `"0.0.1"`. Human accepts each text value in this field. Human does not compare the value with a version.

## Abstractions and hashes

For each abstraction, the provider must do these steps:

1. Calculate a hash for the abstraction.
2. Make an abstraction link. Human uses this link to download the abstraction.
3. When the abstraction changes, change its hash.

The hash is a text value with no spaces. Human does not calculate the hash again. Human only compares the hash with the hash that it keeps. Thus, the hash must change each time that the abstraction files change. The hash must not change when the files do not change. A good hash is the first 16 hexadecimal characters of a SHA-256 of the abstraction files.

A user writes the abstraction link in a `.human` file with the `abs:` prefix:

```text
[the onboarding steps](abs:https://provider.example/abstractions/onboarding)
```

The abstraction link can use `https` or `http`. Use `https`. With `http`, the token goes on the network with no encryption. Human uses the path of the link as the folder name of the download. Thus, a short and stable path is best.

## HEAD

A `HEAD` request to the abstraction link must get only the headers. The answer must have no body. The answer must include the `Human-Hash` header with the hash of the abstraction.

Human sends `HEAD` to read the state of each abstraction link. Thus, the `HEAD` answer must be fast. When human has a token for the site, it sends the token in the `Authorization` header.

```http
HEAD /abstractions/onboarding HTTP/1.1
Host: provider.example
Authorization: Bearer eyJhbGciOi...

HTTP/1.1 200 OK
Human-Hash: 3c81e0a5d2f4b917
Content-Type: application/zip
Content-Length: 48213
```

## GET and the zip

A `GET` request to the abstraction link must get a zip file. The zip file holds the abstraction files. The answer must have these parts:

1. The zip file in the body, with `Content-Type: application/zip`.
2. The `Human-Hash` header, with the same hash as the `HEAD` answer.
3. The `manifest.json` file at the root of the zip. Do not put it in a folder of the zip.

Send the `Content-Length` header. Human uses it to show the progress of the download.

```http
GET /abstractions/onboarding HTTP/1.1
Host: provider.example
Authorization: Bearer eyJhbGciOi...

HTTP/1.1 200 OK
Human-Hash: 3c81e0a5d2f4b917
Content-Type: application/zip
Content-Length: 48213

<zip bytes>
```

The zip must obey these rules:

- Each path must be relative, with `/` between its parts.
- A path must not have a `..` part.
- A path must not be absolute. A path must not start with `/`, `\` or a drive letter such as `C:`.
- An entry must not be a symlink.

Human refuses a zip that does not obey these rules. Then the link gets the state `failed` with the reason `unsafe zip`. Human does not write the files of a refused zip to the disk.

## manifest.json

The `manifest.json` file is at the root of the zip. It has these fields:

| Field | Necessary | Value |
| --- | --- | --- |
| `version` | Yes | A text value. Use the version of these rules: `"0.0.1"`. |
| `name` | Yes | The name of the abstraction. |
| `open` | No | The file that the editor opens first. The path starts at the root of the zip. |
| `iframe` | No | The `https` or `http` link of the page that runs the abstraction. Use `https`. |

Example:

```json
{
    "version": "0.0.1",
    "name": "onboarding",
    "open": "onboarding.human",
    "iframe": "https://<external place>/onboarding/3c81e0a/"
}
```

When the zip has no `manifest.json` at its root, the link gets the state `failed` with the reason `no manifest`.

## Run an abstraction in an iframe

This part is optional. A provider that runs an abstraction puts the `iframe` link in `manifest.json`. The human web editor then shows that page in an iframe.

The iframe page must let other sites show it in a frame:

- Do not send the `X-Frame-Options` header.
- Send the header `Content-Security-Policy: frame-ancestors *`.

The iframe page must use only partitioned cookies. Set the `Partitioned`, `Secure` and `SameSite=None` attributes on each cookie.

The iframe page must not navigate the top page. A link must open in the frame, or in a new tab with `target="_blank"`. Do not use `target="_top"` or `window.top.location`.

```http
GET /onboarding/3c81e0a/ HTTP/1.1
Host: external.example

HTTP/1.1 200 OK
Content-Type: text/html; charset=utf-8
Content-Security-Policy: frame-ancestors *
```

## Messages to the editor

When the iframe page loads, it must send one message to the editor.

When the session is good, send this message:

```js
window.parent.postMessage({ "human": "ready" }, "*");
```

When there is no session, send this message:

```js
window.parent.postMessage({ "human": "login" }, "*");
```

The editor shows a login button when it gets the `login` message. Look at [Login for the iframe](#login-for-the-iframe).

## 401 answers

When a request to the abstraction link or to the iframe link has no valid token or session, answer `401`. This rule applies to `HEAD`, to `GET` and to the iframe link.

The `401` answer must include the `WWW-Authenticate` header. The header gives the link of the protected resource metadata (RFC 9728):

```http
HTTP/1.1 401 Unauthorized
WWW-Authenticate: Bearer resource_metadata="https://<provider>/.well-known/oauth-protected-resource"
```

Human finds the login server from this header. When the header has no `resource_metadata` value, human uses `https://<site of the link>/.well-known/oauth-protected-resource`.

## Login for downloads

This part is necessary only when a user must log in to download an abstraction. When the `Authorization` header has no valid token, answer `401`.

The provider must serve the OAuth device authorization grant (RFC 8628):

- Accept the client_id `human` with no registration.
- Give a refresh token with each access token.
- Serve the protected resource metadata (RFC 9728) at `/.well-known/oauth-protected-resource`. It must name the login server in `authorization_servers`.
- The login server must serve `/.well-known/oauth-authorization-server` (RFC 8414). It must give `device_authorization_endpoint` and `token_endpoint`.
- The `device_authorization_endpoint` gives the short code and the URL that the user opens.
- The `token_endpoint` gives the token after the user approves. It also gives a new token for a refresh token.

Human reads the protected resource metadata:

```http
GET /.well-known/oauth-protected-resource HTTP/1.1
Host: provider.example
```

```json
{
    "resource": "https://provider.example/",
    "authorization_servers": ["https://login.provider.example"]
}
```

Human uses the first value of `authorization_servers`. When this value has a path, human first tries `https://<host>/.well-known/oauth-authorization-server<path>` (RFC 8414 section 3.1). Then it tries `<value>/.well-known/oauth-authorization-server`.

```http
GET /.well-known/oauth-authorization-server HTTP/1.1
Host: login.provider.example
```

```json
{
    "issuer": "https://login.provider.example",
    "device_authorization_endpoint": "https://login.provider.example/device",
    "token_endpoint": "https://login.provider.example/token",
    "grant_types_supported": [
        "urn:ietf:params:oauth:grant-type:device_code",
        "refresh_token"
    ]
}
```

Human asks for a code at the `device_authorization_endpoint`:

```http
POST /device HTTP/1.1
Host: login.provider.example
Content-Type: application/x-www-form-urlencoded

client_id=human
```

```json
{
    "device_code": "GmRhmhcxhwAzkoEqiMEg_DnyEysNkuNhszIySk9eS",
    "user_code": "WDJB-MJHT",
    "verification_uri": "https://login.provider.example/device",
    "verification_uri_complete": "https://login.provider.example/device?user_code=WDJB-MJHT",
    "expires_in": 900,
    "interval": 5
}
```

Human shows the code and the URL to the user. Then human sends a request to the `token_endpoint` one time in each `interval` seconds:

```http
POST /token HTTP/1.1
Host: login.provider.example
Content-Type: application/x-www-form-urlencoded

grant_type=urn:ietf:params:oauth:grant-type:device_code&device_code=GmRhmhcxhwAzkoEqiMEg_DnyEysNkuNhszIySk9eS&client_id=human
```

Before the user approves, answer `400` with the error `authorization_pending`:

```json
{
    "error": "authorization_pending"
}
```

Other errors are `slow_down`, `expired_token` and `access_denied`. On `slow_down`, human adds 5 seconds to the interval. On `expired_token`, human stops. On `access_denied`, the login fails.

After the user approves, answer `200` with the token:

```json
{
    "access_token": "eyJhbGciOiJSUzI1NiIsInR5cCI6IkpXVCJ9.eyJzdWIiOiJ1c2VyIn0.sig",
    "token_type": "Bearer",
    "expires_in": 3600,
    "refresh_token": "8xLOxBtZp8"
}
```

Human keeps the token and the refresh token in `~/.human/credentials`, under the site of the link. Human sends the token in the `Authorization` header of each `HEAD` and `GET`. Before the token expires, human gets a new token with the refresh token:

```http
POST /token HTTP/1.1
Host: login.provider.example
Content-Type: application/x-www-form-urlencoded

grant_type=refresh_token&refresh_token=8xLOxBtZp8&client_id=human
```

When the refresh token is not valid, answer `400` or `401`. Then human deletes the token, and the user must log in again.

## Login for the iframe

This part is necessary only when a user must log in to see the iframe page.

Human sends a `POST` to the iframe link, with the token in the `Authorization` header:

```http
POST /onboarding/3c81e0a/ HTTP/1.1
Host: external.example
Authorization: Bearer eyJhbGciOi...
Content-Type: application/json

{}
```

When the token is not valid, answer `401` with the `WWW-Authenticate` header. Look at [401 answers](#401-answers). Human also sends this `POST` with no token to find the login server.

When the token is valid, answer `200` with a signed URL. The signed URL must expire in some minutes:

```json
{
    "url": "https://external.example/onboarding/3c81e0a/?signature=b64sig&expires=1767225600"
}
```

The human web editor loads the signed URL in the iframe. When the page gets the signed URL, it must do these steps:

1. Check the signature and the expiry. When one of them is not valid, answer `401`.
2. Set a partitioned session cookie.
3. Redirect to the iframe link with no signature.

```http
GET /onboarding/3c81e0a/?signature=b64sig&expires=1767225600 HTTP/1.1
Host: external.example

HTTP/1.1 303 See Other
Set-Cookie: session=c2Vzc2lvbg; Path=/; Secure; HttpOnly; SameSite=None; Partitioned
Location: https://external.example/onboarding/3c81e0a/
```

## How human uses these answers

Human gives each abstraction link a state. This table shows the state that each provider answer gives:

| Provider answer | State of the link | Reason |
| --- | --- | --- |
| `HEAD` gives `200` with `Human-Hash`, and the hash is the hash at the last compile | `lit` | |
| `HEAD` gives `200` with `Human-Hash`, and the hash is not the hash at the last compile | `changed` | |
| Human downloads the zip now | `copying` | |
| `401` on `HEAD` or `GET` | `locked` | |
| `401` on the iframe link | No change | |
| `403` | `failed` | `refused` |
| `404` or `410` on `HEAD` | `muted` | |
| `404` or `410` on `GET` | `muted` | `not found` |
| No answer | `failed` | `no answer` |
| The answer has no `Human-Hash` header | `failed` | `no human hash` |
| A path in the zip has `..`, is absolute or is a symlink | `failed` | `unsafe zip` |
| The zip has no `manifest.json` at its root | `failed` | `no manifest` |
| The download stops before its end | `failed` | `download stopped` |

A `401` answer on the iframe link does not change the state of the link. The human web editor tells the user to log in.

When a link is `locked`, the user can log in with `human login <link>`. For the iframe, the user uses `human login <link> --iframe`. When the `Human-Hash` of a downloaded abstraction is the same as the hash on the server, human does not download it again.
