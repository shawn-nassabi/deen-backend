# Authentication - AWS Cognito & JWT

The Deen backend uses AWS Cognito for user authentication with JWT token validation.

## Table of Contents

- [Overview](#overview)
- [AWS Cognito Setup](#aws-cognito-setup)
- [JWT Token Validation](#jwt-token-validation)
- [Protected Endpoints](#protected-endpoints)
- [Token Structure](#token-structure)
- [Account Deletion Flow](#account-deletion-flow)
- [Troubleshooting](#troubleshooting)

## Overview

### Authentication Flow

```mermaid
sequenceDiagram
    participant User
    participant Frontend
    participant Cognito
    participant Backend
    
    User->>Frontend: Login credentials
    Frontend->>Cognito: Authenticate
    Cognito-->>Frontend: JWT Token
    Frontend->>Backend: API Request + JWT
    Backend->>Cognito: Validate token (JWKS)
    Cognito-->>Backend: Token valid
    Backend-->>Frontend: API Response
```

### Key Components

- **AWS Cognito**: User pool for authentication
- **JWT Tokens**: Bearer tokens for API access
- **JWKS**: Public keys for token validation
- **JWTBearer**: FastAPI dependency for protection

## AWS Cognito Setup

### Environment Variables

```bash
# In .env
COGNITO_REGION=us-east-1
COGNITO_POOL_ID=us-east-1_ABC123DEF
```

### Cognito Configuration

**User Pool**:
- Region: Configured via `COGNITO_REGION`
- Pool ID: Configured via `COGNITO_POOL_ID`
- Authentication flow: User SRP (Secure Remote Password)

**App Client**:
- Created in Cognito User Pool
- No client secret (for public clients like web/mobile apps)
- Enabled authentication flows

### JWKS Endpoint

Cognito provides public keys for JWT validation:

```
https://cognito-idp.{region}.amazonaws.com/{userPoolId}/.well-known/jwks.json
```

Example:
```
https://cognito-idp.us-east-1.amazonaws.com/us-east-1_ABC123DEF/.well-known/jwks.json
```

## JWT Token Validation

### JWTBearer

`models/JWTBearer.py` verifies the token and `core/auth.py` configures it for the
Supabase project (the Cognito setup described above is historical). A token is
accepted only when all of these hold; every failure is a **403**, never a 401:

| Check | Rule |
|---|---|
| Signature | Verified with the JWKS key named by the token's `kid`. The algorithm is the key's own `alg` (ES256 for the live project), never the one in the token header |
| `exp` | Required, not in the past |
| `nbf` | If present, not in the future |
| `iss` | Required, equal to `{SUPABASE_URL}/auth/v1` |
| `aud` | Required, contains `authenticated` |

`exp` and `nbf` allow 30 seconds of clock skew.

`JWTBearer(jwks)` can be built without `issuer`/`audience`, which skips only those
two checks. Routes must use `core.auth.auth`, which always sets both.

With `ENV=development`, `DevBypassBearer` skips all of this and every request runs
as `dev-user-001`.

### Loading JWKS

`core/auth.py` fetches `{SUPABASE_URL}/auth/v1/.well-known/jwks.json` once, at import.
Restart the backend after a key rotation.

## Protected Endpoints

### Applying Authentication

**In main.py**:

```python
from fastapi import Depends
from models.JWTBearer import JWTBearer
from core.auth import auth

# Protect entire router
app.include_router(
    chat.chat_router,
    dependencies=[Depends(auth)]
)

# Protect individual endpoint
@app.get("/protected", dependencies=[Depends(auth)])
def protected_route():
    return {"message": "You're authenticated!"}
```

### Accessing User Info

```python
from models.JWTBearer import JWTAuthorizationCredentials
from fastapi import Depends

@router.get("/me")
async def get_user_info(credentials: JWTAuthorizationCredentials = Depends(auth)):
    user_id = credentials.claims.get("sub")
    email = credentials.claims.get("email")
    username = credentials.claims.get("cognito:username")
    
    return {
        "user_id": user_id,
        "email": email,
        "username": username
    }
```

### Public Endpoints

Some endpoints don't require authentication:

```python
@app.get("/health")  # No Depends(auth)
def health():
    return {"status": "ok"}
```

### Acting as Yourself

`core/authz.py` holds the checks routes add on top of `auth`:

- `current_user_id`: the token's `sub`; a token without one is a 403.
- `forbid_other_user`: a `user_id` sent by the client must be the caller's own id,
  otherwise 403. This covers `/user-progress`, `POST /primers/personalized`,
  `POST /primers/personalized/stream`, `POST /hikmah/pages/{id}/quiz-submit` and
  `POST /hikmah/elaborate/stream` (where `user_id` is optional: omit it and no
  memory notes are taken).
- Chat history is stored under `{sub}:{session_id}` on every chat route, so a
  `session_id` only ever names one of the caller's own chats.

### Admin Endpoints

`require_admin` allows only the user ids listed in the `ADMIN_USER_IDS` environment
variable (comma-separated `sub` values). Everyone else gets a 403, and when the
variable is empty that is everyone. It protects:

- `/admin/memory/*`, dashboard included. There is no exception for reading your own data.
- Quiz authoring under `/hikmah/pages/{lesson_content_id}/quiz-questions`: `POST`,
  `GET .../admin`, and `GET`, `PUT`, `PATCH`, `DELETE` on `.../{question_id}`.
  `GET .../quiz-questions` and `quiz-submit` stay open to every signed-in user.
- Writes to lessons, lesson content and hikmah trees, and creating, deleting or
  listing all `/users` rows.

For local development set `ADMIN_USER_IDS=dev-user-001`. For the dev and production
servers, see [Setting admins](../README.md#setting-admins-admin_user_ids) in the README.

## Token Structure

### JWT Claims

The claims of a Supabase access token that this backend uses:

```json
{
  "sub": "abc-123-def-456",              // User ID (UUID)
  "email": "user@example.com",
  "aud": "authenticated",
  "iss": "https://xxxx.supabase.co/auth/v1",
  "exp": 1705420800,                     // Expiration timestamp
  "iat": 1705334400                      // Issued at timestamp
}
```

### Important Claims

- **sub**: Unique user identifier (use this for user_id)
- **email**: User's email address
- **exp**: Expiration time (Unix timestamp), required
- **iss**: Issuer, required (`{SUPABASE_URL}/auth/v1`)
- **aud**: Audience, required (`authenticated`)

### Token Types

**ID Token**:
- Contains user information (claims)
- Used for authentication
- Short-lived (typically 1 hour)

**Access Token**:
- Used for API authorization
- Contains scopes/permissions
- Can be used interchangeably with ID token in this app

**Refresh Token**:
- Used to obtain new ID/access tokens
- Longer-lived
- Handled by frontend

## Account Deletion Flow

### Complete Deletion Process

**File**: `api/account.py`

```python
@router.delete("/me", status_code=204)
async def delete_my_account(
    credentials: JWTAuthorizationCredentials = Depends(auth),
    db: Session = Depends(get_db)
):
    # 1. Extract user_id from JWT
    user_id = credentials.claims.get("sub")
    
    # 2. Delete all database data
    deleted_counts = delete_user_data(user_id, db)
    
    # 3. Clear Redis sessions
    sessions_cleared = clear_user_redis_sessions(user_id)
    
    # 4. Delete from Supabase Auth via Admin API (v1.1+)
    response = httpx.delete(
        f"{SUPABASE_URL}/auth/v1/admin/users/{user_id}",
        headers={"Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}"},
    )
    # 404 treated as success — user already removed
    
    return None  # 204 No Content
```

### What Gets Deleted

1. **Database**: User progress, memory profiles, events, consolidations
2. **Redis**: All session data for user
3. **Supabase Auth**: User account completely removed via Admin API

### Service Role Key Required

For account deletion, `SUPABASE_SERVICE_ROLE_KEY` must be set in `.env`. This key is available in:
Supabase Dashboard → Project Settings → API → `service_role`

## Frontend Integration

### Obtaining Tokens

**Using AWS Amplify** (recommended):

```javascript
import { Auth } from 'aws-amplify';

// Configure Amplify
Auth.configure({
  region: 'us-east-1',
  userPoolId: 'us-east-1_ABC123',
  userPoolWebClientId: 'app-client-id'
});

// Sign in
const user = await Auth.signIn(username, password);

// Get JWT token
const session = await Auth.currentSession();
const idToken = session.getIdToken().getJwtToken();

// Use in API calls
fetch('http://localhost:8000/chat', {
  headers: {
    'Authorization': `Bearer ${idToken}`,
    'Content-Type': 'application/json'
  },
  body: JSON.stringify({...})
});
```

### Token Refresh

Tokens expire after ~1 hour. Frontend should:

1. Check expiration before API calls
2. Refresh token if expired
3. Retry failed requests with new token

```javascript
async function makeAuthenticatedRequest(url, options, isRetry = false) {
  // Check if token is expired
  const session = await Auth.currentSession();
  const token = session.getIdToken().getJwtToken();
  
  // Make request
  const response = await fetch(url, {
    ...options,
    headers: {
      ...options.headers,
      'Authorization': `Bearer ${token}`
    }
  });
  
  // An expired token is a 403, the same status as "not allowed",
  // so refresh and retry at most once
  if (response.status === 403 && !isRetry) {
    await Auth.currentSession();  // Forces refresh
    return makeAuthenticatedRequest(url, options, true);
  }
  
  return response;
}
```

## Troubleshooting

### Common Issues

**Invalid Token Error**:
```
403 Forbidden: JWK invalid
403 Forbidden: JWK public key not found
```

**Causes**:
- Token expired (check `exp` claim)
- Token from a different Supabase project, e.g. dev vs prod (check `iss` against `SUPABASE_URL`)
- Not a signed-in user's token (`aud` must contain `authenticated`)
- JWKS cache stale (restart backend)

**Solutions**:
- Refresh token on frontend
- Verify environment variables
- Check Cognito configuration
- Restart backend to reload JWKS

---

**Missing Authorization Header**:
```
403 Forbidden: Invalid authorization code
```

**Cause**: No `Authorization` header sent

**Solution**: Ensure frontend sends:
```javascript
headers: {
  'Authorization': `Bearer ${token}`
}
```

---

**Wrong Scheme**:
```
403 Forbidden: Invalid authentication scheme
```

**Cause**: Using wrong auth scheme (e.g., `Basic` instead of `Bearer`)

**Solution**: Must use `Bearer` scheme

---

**User Not Found in Cognito**:
```
UserNotFoundException when deleting account
```

**Cause**: User already deleted or doesn't exist

**Solution**: This is handled gracefully in code (not an error)

### Debugging

**Check Token Claims**:

```python
# Decode without verification (for debugging only!)
from jose import jwt

token = "eyJ..."
claims = jwt.get_unverified_claims(token)
print(claims)
```

**Test Endpoint**:

```bash
# Get user info from token
curl -X GET "http://localhost:8000/account/me" \
  -H "Authorization: Bearer YOUR_TOKEN"
```

**Verify JWKS Loading**:

```python
# Check if JWKS loaded correctly
from core.auth import jwks
print(jwks)  # Should show keys array
```

## Security Best Practices

1. **Never log tokens** - They're secrets
2. **Use HTTPS in production** - Prevents token theft
3. **Short token lifetimes** - Limit exposure window
4. **Rotate secrets** - If JWKS changes, restart backend
5. **Validate all claims** - Don't trust token blindly
6. **Use refresh tokens** - Don't ask users to re-login frequently

## See Also

- [API Reference](API_REFERENCE.md) - Protected endpoints
- [Account API](API_REFERENCE.md#account-management) - Account management endpoints
- [Deployment](DEPLOYMENT.md) - Production authentication setup
