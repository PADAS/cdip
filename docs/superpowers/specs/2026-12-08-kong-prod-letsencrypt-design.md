# Kong prod TLS (`cdip-prod01`): move from wildcard secret to cert-manager + Let's Encrypt

Date: 2026-12-08
Status: implemented 2026-12-08 (old secrets still to be deleted after 2026-12-27)
Companion to: `2026-12-08-keycloak-managed-cert-design.md`

## Intent

`cdip-prod01.pamdas.org` (portal) and `cdip-api-prod01.pamdas.org` (v1 API) are served by Kong in
cluster `cdip-prod01`, project `cdip-78ca`, using the same hand-rotated GoDaddy `*.pamdas.org`
wildcard as Keycloak. It expires **2026-12-27 18:26 UTC**, and wildcard lifetimes are now about 198
days, so manual rotation recurs twice a year. We want these two hostnames to issue and renew on
their own.

## Goals

- Both hostnames get a cert that is issued and renewed with no human step.
- Cut over with no interruption to the portal or to API clients.
- Kong's routing, plugins, load balancer IP and DNS stay exactly as they are.

## Non-goals

- Keycloak (covered by the companion spec; different mechanism).
- Upgrading Kong (3.4) or the ingress controller (2.12), or collapsing the duplicate
  Ingress + Gateway definitions into one.
- Moving the hand-applied manifests into Terraform.
- Certificate expiry alerting (worth a follow-up; not required for this change).

## Anti-goals

- Reaching 2026-12-27 depending solely on new automation. A renewed wildcard must be in hand as a
  fallback before then.
- Burning Let's Encrypt production rate limits while debugging.

## Current state (verified 2026-12-08)

- Kong: Helm release `kong` in namespace `kong-ingress` (chart 2.30.0, Kong 3.4, KIC 2.12, Postgres
  backed, 3 replicas). Service `kong-kong-proxy` is `type: LoadBalancer`, a passthrough network LB
  at `35.222.10.38`, ports 80 and 443. Kong terminates TLS itself, which is why a Google-managed
  cert cannot be attached as it is for Keycloak.
- Both hostnames resolve to `35.222.10.38`, no AAAA records. `pamdas.org` is in Route53, no CAA.
- Two objects in namespace `cdip-prod01` define the hosts:
  - Ingress `cdip-kong-ingress` (`kubernetes.io/ingress.class: kong`), `spec.tls` -> secret
    `ingress-tls-20261227`. This is the cert being served.
  - Gateway `kong` with HTTPS listeners for both hosts whose `certificateRefs` point at an older
    secret, `ingress-tls-20240922`. Two HTTPRoutes attach to it.
- The Ingress carries `konghq.com/override: customized-kong-ingress`, which restricts its routes to
  HTTPS. Plain HTTP today: the portal host answers with an OIDC redirect to Keycloak, the API host
  answers 404.
- One global plugin, `global-ip-restriction`: a deny list with a single /32. It does not block
  Let's Encrypt's validators.
- cert-manager is not installed. An `IngressClass` named `kong` exists.
- The v2 cluster's issuers use DNS-01 against Cloud DNS. That is not available here without
  putting AWS credentials for Route53 into the cluster.

## Approaches

1. **cert-manager + Let's Encrypt with HTTP-01 through Kong (chosen).** Same tool the team runs in
   v2. cert-manager creates a short-lived, path-specific challenge route through Kong on port 80;
   Kong's routing, IP and DNS do not change. The ingress controller reloads the cert when the
   secret changes, so renewal needs nothing from us. Trade-off: one more controller on the legacy
   cluster, and issuance depends on port 80 reaching the challenge route.
2. **Google HTTPS load balancer in front of Kong with a managed cert.** Matches Keycloak, no new
   controller. Rejected: new IP and DNS change, different client-IP and timeout behaviour on the
   main API path, and Kong would still need a backend cert. Too much change for the time available.
3. **Kong's built-in ACME plugin.** No new components. Rejected: it would create certificates for
   hostnames the ingress controller already manages certificates for; that combination is untested
   here.
4. **cert-manager with DNS-01 on Route53.** Rejected: needs long-lived AWS credentials stored in
   the cluster for a zone that is shared with EarthRanger.
5. **Keep rotating the wildcard.** Rejected as the end state; kept as the fallback.

## Design

### Components

- **cert-manager**, installed by Helm into a new `cert-manager` namespace, as a hand-managed
  release like the existing `kong` one. Use the current stable chart that supports Kubernetes 1.35
  (v2 is pinned to 1.14.5, which is too old for this cluster). CRDs installed with the chart.
- **Two ClusterIssuers**, `letsencrypt-staging` and `letsencrypt-prod` (same names as v2), each with
  one solver: `http01.ingress.ingressClassName: kong`. Contact email: the same address the v2
  issuers use.
- **One Certificate**, `cdip-prod01` in namespace `cdip-prod01`, `dnsNames` =
  `cdip-prod01.pamdas.org`, `cdip-api-prod01.pamdas.org`, writing secret `cdip-prod01-le-tls`.
  A standalone Certificate rather than an Ingress annotation, because both the Ingress and the
  Gateway consume the secret.

### Rollout

1. Obtain the renewed wildcard from whoever rotates it for EarthRanger and keep it ready. Do not
   load it unless needed.
2. Install cert-manager; confirm its three deployments are ready. Nothing references it yet, so
   this step cannot affect traffic.
3. Create both ClusterIssuers; confirm `Ready`.
4. **Prove the challenge path with staging.** Create a temporary Certificate against
   `letsencrypt-staging` writing `cdip-prod01-le-staging-tls`, which nothing references. It must
   reach `Ready` for both hostnames. This is the test of the one real unknown: that a path-specific
   challenge route on port 80 wins over the existing catch-all routes (the solver Ingress does not
   carry the HTTPS-only override or the OIDC and key-auth plugins). Delete the temporary
   Certificate and secret afterwards.
5. Create the real Certificate against `letsencrypt-prod`; wait for `Ready`. Inspect the secret:
   SANs are both hostnames, issuer is Let's Encrypt.
6. Switch: change the Ingress `spec.tls[0].secretName` and all Gateway HTTPS listeners'
   `certificateRefs` to `cdip-prod01-le-tls`. The old secret stays in the namespace.
7. Verify (below).
8. After 2026-12-27, delete the `ingress-tls-*` secrets in `cdip-prod01` once nothing refers to them.

If step 4 cannot be made to pass by **2026-12-18**, load the renewed wildcard as
`ingress-tls-<expiry>` the usual way and continue this work without the deadline.

### Verification

- `openssl s_client` against both hostnames shows a Let's Encrypt cert whose SANs include that
  hostname, with a verify return code of 0.
- Portal login at `https://cdip-prod01.pamdas.org` works end to end.
- An authenticated call to `https://cdip-api-prod01.pamdas.org` succeeds; Kong proxy logs show no
  new TLS errors; API request volume in the hour after the switch matches the hour before.
- `kubectl get certificate -n cdip-prod01` shows `Ready` with a renewal time about 30 days before
  expiry.

### Rollback

Point the Ingress and Gateway listeners back at `ingress-tls-20261227` (valid until 2026-12-27),
or at the renewed wildcard after that. cert-manager can stay installed; it is inert when nothing
uses its secret.

## Risks

- **Challenge route not reachable on port 80.** The main unknown; step 4 exists to find out on
  staging, where failures cost nothing.
- **Issuer change for API clients.** `cdip-api-prod01` is called by third-party integrations and
  devices. The chain moves from GoDaddy to Let's Encrypt (ISRG Root X1). Current trust stores
  include it; very old embedded clients may not. Watch API volume and error rate after the switch;
  rollback is a one-line patch.
- **Renewal depends on the same path staying open.** A future Kong change that blocks
  `/.well-known/acme-challenge/` on port 80 breaks renewal silently until about 30 days before
  expiry. Expiry alerting is the mitigation and is a suggested follow-up.
- **Which object's cert Kong serves.** Ingress and Gateway currently disagree and the Ingress's
  wins. Updating both in the same step removes the ambiguity.
- **Let's Encrypt rate limits.** Five failed validations per hostname per hour, and a weekly cap on
  duplicate certs. Staging first; do not delete and recreate the production Certificate to "retry".

## Left to the builder

- Exact cert-manager chart version and Helm values (defaults are fine; no Prometheus stack to wire).
- Where the applied manifests live. Suggested: `docs/ops/cdip-prod01/`, beside the Keycloak ones in
  `docs/ops/cdip-auth/`.
