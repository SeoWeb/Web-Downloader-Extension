# Auth Email Notifications Specification

## Purpose

Best-effort transactional email for the auth-service: a minimal SMTP mailer built on the Python standard library, the duplicate-registration notification sent to existing account holders, and per-recipient throttling so repeated attempts cannot mail-bomb anyone. Sending never blocks or fails the registration response.

## ADDED Requirements

### Requirement: SMTP Mailer

The auth-service SHALL provide a minimal SMTP mailer built on the Python standard library (`smtplib`, `email.message.EmailMessage`), configured via environment variables (`SMTP_HOST`, `SMTP_PORT`, `SMTP_USER`, `SMTP_PASSWORD`, `MAIL_FROM`, `MAIL_FROM_NAME`, `SMTP_TIMEOUT_SECS`), and sending MUST be best-effort: failures MUST be logged and MUST NOT propagate to callers.

#### Scenario: SMTP not configured

- **WHEN** `SMTP_HOST` is unset
- **THEN** the mailer MUST skip delivery and log once, and calling code MUST proceed as if the send succeeded

#### Scenario: Send failure

- **WHEN** the SMTP server is unreachable or rejects the message
- **THEN** the mailer MUST log the failure and return without raising

### Requirement: Duplicate-Registration Notification

The auth-service SHALL notify the existing account holder by email when a registration is attempted with an email that already has an account. The notification MUST be sent asynchronously (never delaying or failing the registration response), MUST go only to the stored email address, and its content MUST NOT include any information useful to an attacker beyond what the email recipient already knows (no codes, no account details).

#### Scenario: Notification content

- **WHEN** a duplicate registration triggers a notification
- **THEN** the email MUST state that a registration attempt was made, that the existing account was not changed and remains safe, and MUST direct the recipient to sign in if it was them or ignore it otherwise

#### Scenario: Response independence

- **WHEN** the notification send fails or is skipped
- **THEN** the register response MUST be byte-identical to the case where the email was sent

### Requirement: Notification Throttling

The auth-service SHALL throttle duplicate-registration notifications to at most one email per recipient per 60 minutes using a Redis key (`SET NX EX 3600`), and MUST skip the send when Redis is unavailable (fail-closed for sending).

#### Scenario: Repeated attempts

- **WHEN** duplicate registrations for the same email occur more than once within 60 minutes
- **THEN** the account holder MUST receive at most one notification

#### Scenario: Redis unavailable

- **WHEN** Redis cannot be reached
- **THEN** the mailer MUST skip the notification and register MUST still return the uniform generic response
