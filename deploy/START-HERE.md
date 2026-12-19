# Run TheoremGate with Docker

**Beta candidate only.** This guide builds from the repository source; no prebuilt image archive is supplied or required. Docker with Linux containers and Compose 2.24.4+ are required.

## Build and start

From this `deploy` directory:

```sh
docker compose -f compose.easy.yaml up -d --build --wait
```

Open **http://localhost:8080**. First start creates synthetic starter identities, a team, a repository policy, and SQLite state in the named `theoremgate-data` volume. Replace the starter configuration with individually assigned identities and reviewed repository policies before team use. Later starts retain the volume; this setup does not import an existing database.

If port 8080 is occupied, set `THEOREMGATE_PORT` before starting. Retrieve the local administrator credential only when needed:

```sh
docker compose -f compose.easy.yaml exec theoremgate cat /data/state/admin.token
```

Do not paste credentials into chat, Git, or shared logs. Never give the administrator credential to an AI client.

## Client configuration

Each setup run regenerates `/data/client-setup.zip` with secret-free MCP configuration and guidance. Set `THEOREMGATE_PUBLIC_URL`, `THEOREMGATE_CLIENT_TEAM`, and `THEOREMGATE_CLIENT_REPOSITORY` to values clients can actually reach and use before starting.

```sh
docker compose -f compose.easy.yaml cp theoremgate:/data/client-setup.zip ./client-setup.zip
```

Extract into a fresh directory, read `READ-ME-FIRST.md`, and merge only the relevant files into the target repository. Existing instructions and MCP servers must not be overwritten. No personal tokens are included.

For an existing checkout, the CLI can preflight and apply client configuration:

```sh
theoremgate onboard --directory PATH_TO_REPOSITORY --url https://YOUR_THEOREMGATE_URL --team YOUR_TEAM --repository YOUR_REPOSITORY --transport http --client claude --client codex --client visualstudio
```

Onboarding replaces files atomically and rolls back handled errors, but multiple files are not one filesystem transaction. Review the result after any interrupted run. Visual Studio uses the Docker stdio bridge and needs the same reviewed image version locally; VS Code uses a password prompt. IDE trust and sign-in remain explicit developer actions.

## HTTPS overlay

Use an operator-controlled domain, configure `THEOREMGATE_DOMAIN` and `ACME_EMAIL`, and allow the required Caddy validation and HTTPS traffic:

```sh
docker compose -f compose.easy.yaml -f compose.easy-https.yaml up -d --build --wait
```

Keep both `-f` arguments on later lifecycle commands. This is bearer authentication, not SSO or MFA. Do not expose the HTTP-only starter port to the internet.

## Stop, back up, and update

```sh
docker compose -f compose.easy.yaml stop
docker compose -f compose.easy.yaml up -d --build --wait
```

Never run `down -v`: it deletes the data volume. Volume persistence is not a backup. Back up the SQLite database, `/data/state` configuration, and credentials with restricted access, store them off-host, and test restoration before using real data. The state backup contains secrets and must never be committed.

Review schema compatibility before updates or rollback. The beta uses static bearer tokens and single-host SQLite; it does not provide SSO, MFA, high availability, or multi-region deployment. Verification must run in an isolated CI worker—the bundled runner is not an OS sandbox.
