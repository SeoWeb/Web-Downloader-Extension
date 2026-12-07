## MODIFIED Requirements

### Requirement: Register Page

The frontend SHALL expose a `/register` route that calls `POST /api/v1/auth/register` and shows a uniform outcome: it MUST NOT auto-login and MUST NOT reveal whether the submitted email is already registered.

#### Scenario: Successful registration

- **WHEN** the user submits a valid, previously unregistered email, a password ≥ 8 characters, and a name
- **THEN** the Route Handler MUST proxy to the gateway without setting session cookies
- **AND** the page MUST show a generic confirmation that an account was created (if the email is new) with a sign-in link to `/login` carrying the submitted email as a prefill, instead of redirecting to `/app/onboarding`

#### Scenario: Email already registered

- **WHEN** the user submits an email that already has an account
- **THEN** the page MUST show the exact same confirmation and sign-in link as the new-email case
- **AND** MUST NOT display an error, conflict message, or any indication that the email exists

#### Scenario: Weak password

- **WHEN** the user types a password
- **THEN** the form MUST show a client-side strength indicator and MUST NOT allow submission until ≥ 8 characters
- **AND** server-side validation remains authoritative (the form MUST still display any 400 error from the gateway)
