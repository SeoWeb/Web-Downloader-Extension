## MODIFIED Requirements

### Requirement: Canonical Proto Directory

All inter-service contracts SHALL live under `pagepocket/proto/` with one `.proto` file per service, in `proto3` syntax, and a `package` name matching the service.

#### Scenario: Required proto files

- **WHEN** the backend workspace is created
- **THEN** `pagepocket/proto/` MUST contain exactly `auth.proto` (package `auth`), `archive.proto` (package `archive`), `library.proto` (package `library`), `search.proto` (package `search`), and `share.proto` (package `share`)

#### Scenario: Required service RPCs

- **WHEN** the proto files are authored
- **THEN** they MUST declare at minimum: `AuthService { Register, Login, Verify, Refresh, Logout, ChangePassword, GetTokenVersion }`, `ArchiveService { IngestPage, GetPage, ListPages, DeletePage, GetPageContent }`, `LibraryService { CreateCollection, GetCollection, ListCollections, UpdateCollection, DeleteCollection, AddPageToCollection, RemovePageFromCollection }`, `SearchService { IndexPage, RemovePage, Search }`, `ShareService { CreateShareLink, GetShareLink, RevokeShareLink, ValidateToken }`
