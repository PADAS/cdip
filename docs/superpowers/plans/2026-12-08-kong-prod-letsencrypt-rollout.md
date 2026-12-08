# Kong Prod Let's Encrypt Rollout Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Serve `cdip-prod01.pamdas.org` and `cdip-api-prod01.pamdas.org` from a self-renewing Let's Encrypt certificate instead of the hand-rotated wildcard, with no interruption, before 2026-12-27.

**Architecture:** Install cert-manager on `cdip-prod01`, add staging and production Let's Encrypt ClusterIssuers that solve HTTP-01 through the existing Kong ingress class, and issue one Certificate for both hostnames into a new secret. Prove issuance on staging first, then repoint the Kong Ingress and the Kong Gateway listeners at the new secret in one step.

**Tech Stack:** GKE 1.35, Helm, cert-manager (jetstack chart, latest is v1.21.3 as of 2026-12-08), Kong 3.4 + Kubernetes Ingress Controller 2.12, `kubectl`, `openssl`.

**Spec:** `docs/superpowers/specs/2026-12-08-kong-prod-letsencrypt-design.md`

## Global Constraints

- Every `kubectl` uses `--context cdip-prod`; every `helm` uses `--kube-context cdip-prod`.
- This is production. Each step marked **MUTATES PROD** needs the operator's explicit go-ahead when it is run; approval of this plan is not that go-ahead.
- Names, verbatim: namespace `cert-manager`; ClusterIssuers `letsencrypt-staging` and `letsencrypt-prod`; Certificate `cdip-prod01` in namespace `cdip-prod01`; secret `cdip-prod01-le-tls`; staging Certificate `cdip-prod01-staging` writing `cdip-prod01-le-staging-tls`; hostnames `cdip-prod01.pamdas.org`, `cdip-api-prod01.pamdas.org`; current secret `ingress-tls-20261227`.
- Do not change the Kong Helm release, the `kong-kong-proxy` Service, DNS, the HTTPRoutes, any Kong plugin, or the `customized-kong-ingress` override.
- Do not delete and recreate the production Certificate to retry a failure. Diagnose with the Challenge and Order objects instead (rate limits: 5 failed validations per hostname per hour).
- Staging must pass (Task 2) before any production issuance (Task 3).
- If Task 2 has not passed by **2026-12-18**, stop, load the renewed wildcard the usual way, and resume without the deadline.
- Commit only if the operator asks.

## Review Focus

1. **The challenge request on port 80 is caught by an existing catch-all route** (the portal host's OIDC redirect, or the API host's 404) instead of the solver. Expected: the solver answers with the token. Pinned by Task 2 Step 4.
2. **Only one of the two hostnames validates.** The hosts behave differently on plain HTTP today. Expected: both authorizations valid. Pinned by Task 2 Step 5 (per-hostname check).
3. **The cert-manager admission webhook is unreachable**, so creating an issuer or Certificate hangs or errors. Pinned by Task 1 Step 5.
4. **Kong keeps serving the old cert on one host after the switch** because the Gateway listener, not the Ingress, is the source Kong uses for it. Expected: both hosts serve Let's Encrypt. Pinned by Task 4 Step 4 (both hostnames, repeated to cover all three Kong replicas).
5. **API clients that do not trust the Let's Encrypt chain.** Expected: API request volume and error rate unchanged. Pinned by Task 4 Step 5.

## Files

All under `docs/ops/cdip-prod01/` (new directory):

- Create: `cert-manager-values.yaml` — Helm values for the cert-manager release.
- Create: `clusterissuers.yaml` — both ClusterIssuers.
- Create: `certificate-staging.yaml` — the temporary staging Certificate.
- Create: `certificate.yaml` — the production Certificate.
- Create: `ROLLBACK.md` — the two rollback commands from Task 4, and the pre-change secret names.
- Create: `README.md` — what is installed, how to check certificate status, link to the spec.

---

### Task 0: Fallback in hand (operator, not an agent)

- [ ] **Step 1:** Ask whoever rotates `*.pamdas.org` for EarthRanger for the renewed wildcard cert and key, and confirm when it will be available. Do not load it. Record in `README.md` who holds it.

---

### Task 1: Install cert-manager

**Files:** Create `docs/ops/cdip-prod01/cert-manager-values.yaml`

**Produces:** a running cert-manager with CRDs and a working admission webhook. Nothing references it, so traffic cannot be affected.

- [ ] **Step 1: Confirm the chart version supports this cluster**

Check the cert-manager supported-releases page for the newest release line listing Kubernetes 1.35. Use chart `v1.21.3` if it does; otherwise the newest version that does. Record the chosen version in `README.md`.

- [ ] **Step 2: Confirm nothing is there already**

```bash
kubectl --context cdip-prod get ns cert-manager
kubectl --context cdip-prod get crd | grep cert-manager.io
```

Expected: `NotFound`, and no CRDs.

- [ ] **Step 3: Write `cert-manager-values.yaml`**

```yaml
crds:
  enabled: true
  keep: true
```

Nothing else; chart defaults for the rest.

- [ ] **Step 4: Install — MUTATES PROD** (after go-ahead)

```bash
helm --kube-context cdip-prod install cert-manager jetstack/cert-manager \
  --namespace cert-manager --create-namespace --version <chosen> \
  -f docs/ops/cdip-prod01/cert-manager-values.yaml --wait --timeout 5m
```

- [ ] **Step 5: Verify, including the webhook**

```bash
kubectl --context cdip-prod -n cert-manager get deploy
kubectl --context cdip-prod apply --dry-run=server -f - <<'EOF'
apiVersion: cert-manager.io/v1
kind: Issuer
metadata: {name: webhook-probe, namespace: cert-manager}
spec: {selfSigned: {}}
EOF
```

Expected: `cert-manager`, `cert-manager-cainjector`, `cert-manager-webhook` all `1/1`; the server dry-run prints `issuer.cert-manager.io/webhook-probe created (server dry run)`, which proves the API server can reach the webhook. If it times out, check for a firewall rule allowing the control plane to reach the webhook pod port, and stop.

**Rollback:** `helm --kube-context cdip-prod uninstall cert-manager -n cert-manager`.

---

### Task 2: Issuers, and prove the challenge path on staging

**Files:** Create `clusterissuers.yaml`, `certificate-staging.yaml`

**Consumes:** cert-manager from Task 1.
**Produces:** two `Ready` ClusterIssuers, and proof that HTTP-01 works through Kong for both hostnames.

- [ ] **Step 1: Write `clusterissuers.yaml`**

Two `cert-manager.io/v1` `ClusterIssuer` objects:

| name | `spec.acme.server` | `privateKeySecretRef.name` |
|---|---|---|
| `letsencrypt-staging` | `https://acme-staging-v02.api.letsencrypt.org/directory` | `letsencrypt-staging` |
| `letsencrypt-prod` | `https://acme-v02.api.letsencrypt.org/directory` | `letsencrypt-prod` |

Each with one solver: `http01: { ingress: { ingressClassName: kong } }`.

`spec.acme.email`: ask the operator. The v2 issuers use `devops@earthragner.com`, which looks like a misspelling of `earthranger`; do not copy it without confirming.

- [ ] **Step 2: Apply — MUTATES PROD** (after go-ahead), then verify

```bash
kubectl --context cdip-prod apply -f docs/ops/cdip-prod01/clusterissuers.yaml
kubectl --context cdip-prod get clusterissuer
```

Expected: both `READY True` within a minute.

- [ ] **Step 3: Write and apply `certificate-staging.yaml` — MUTATES PROD** (after go-ahead)

`Certificate` `cdip-prod01-staging`, namespace `cdip-prod01`, `secretName: cdip-prod01-le-staging-tls`, `dnsNames` = both hostnames, `issuerRef: { name: letsencrypt-staging, kind: ClusterIssuer }`.

This creates two temporary solver Ingresses, Services and pods in `cdip-prod01`, routed by Kong at `/.well-known/acme-challenge/<token>` only.

- [ ] **Step 4: Check the challenge route answers on port 80, per hostname**

```bash
kubectl --context cdip-prod -n cdip-prod01 get challenge \
  -o jsonpath='{range .items[*]}{.spec.dnsName}{" "}{.spec.token}{" "}{.status.state}{" "}{.status.reason}{"\n"}{end}'
curl -si http://<dnsName>/.well-known/acme-challenge/<token> | head -5     # once per challenge
```

Expected: `HTTP/1.1 200` with a body starting with the token. A `302` to `cdip-auth.pamdas.org` or a `404` means an existing route won: capture `kubectl -n cdip-prod01 get ingress` and the Challenge `reason`, then delete the staging Certificate and stop. Do not work around it by editing Kong routes or plugins without going back to the operator.

(Challenges disappear once validated; if they are already gone, go to Step 5.)

- [ ] **Step 5: Confirm staging issuance for both hostnames**

```bash
kubectl --context cdip-prod -n cdip-prod01 get certificate cdip-prod01-staging
kubectl --context cdip-prod -n cdip-prod01 get secret cdip-prod01-le-staging-tls \
  -o jsonpath='{.data.tls\.crt}' | base64 -d | openssl x509 -noout -issuer -ext subjectAltName
```

Expected: `READY True` within 5 minutes; issuer contains `(STAGING)`; SANs list both hostnames.

- [ ] **Step 6: Confirm live traffic was untouched**

```bash
for h in cdip-prod01.pamdas.org cdip-api-prod01.pamdas.org; do
  echo | openssl s_client -connect $h:443 -servername $h 2>/dev/null | openssl x509 -noout -issuer -enddate; done
```

Expected: GoDaddy, `Dec 27 18:26:41 2026 GMT`, on both.

- [ ] **Step 7: Remove the staging artifacts — MUTATES PROD**

```bash
kubectl --context cdip-prod -n cdip-prod01 delete certificate cdip-prod01-staging
kubectl --context cdip-prod -n cdip-prod01 delete secret cdip-prod01-le-staging-tls
kubectl --context cdip-prod -n cdip-prod01 get ingress
```

Expected: only `cdip-kong-ingress` remains.

---

### Task 3: Issue the production certificate (not yet served)

**Files:** Create `certificate.yaml`

**Produces:** secret `cdip-prod01-le-tls` holding a Let's Encrypt production cert. Nothing serves it yet.

- [ ] **Step 1: Write and apply `certificate.yaml` — MUTATES PROD** (after go-ahead)

`Certificate` `cdip-prod01`, namespace `cdip-prod01`, `secretName: cdip-prod01-le-tls`, `dnsNames` = both hostnames, `issuerRef: { name: letsencrypt-prod, kind: ClusterIssuer }`.

- [ ] **Step 2: Verify**

```bash
kubectl --context cdip-prod -n cdip-prod01 get certificate cdip-prod01 \
  -o jsonpath='{.status.conditions[?(@.type=="Ready")].status}{" notAfter="}{.status.notAfter}{" renew="}{.status.renewalTime}{"\n"}'
kubectl --context cdip-prod -n cdip-prod01 get secret cdip-prod01-le-tls \
  -o jsonpath='{.data.tls\.crt}' | base64 -d | openssl x509 -noout -issuer -dates -ext subjectAltName
```

Expected: `True`, `notAfter` about 90 days out, `renew` about 30 days before that; issuer is Let's Encrypt and not staging; SANs list both hostnames. Re-run Task 2 Step 6: still GoDaddy on both.

If it does not go `Ready` in 10 minutes: `kubectl describe` the Certificate, its Order and Challenges, and report. Do not delete and recreate.

---

### Task 4: Switch Kong to the new secret

**Files:** Create `ROLLBACK.md`

**Consumes:** `cdip-prod01-le-tls` from Task 3.

- [ ] **Step 1: Record the pre-change state**

```bash
kubectl --context cdip-prod -n cdip-prod01 get ingress cdip-kong-ingress -o jsonpath='{.spec.tls}{"\n"}'
kubectl --context cdip-prod -n cdip-prod01 get gateway kong \
  -o jsonpath='{range .spec.listeners[*]}{.name}{" "}{.tls.certificateRefs[0].name}{"\n"}{end}'
```

Expected today: Ingress -> `ingress-tls-20261227`; Gateway listeners index 1 (`cdip-prod01-pamdas-org-https`) and index 3 (`cdip-api-prod01-pamdas-org-https`) -> `ingress-tls-20240922`. If the listener order differs, adjust the indexes in Step 3 and in the rollback. Write the values and the rollback commands below into `ROLLBACK.md`.

- [ ] **Step 2: Take a baseline of API traffic**

Note the request count and 4xx/5xx counts for `cdip-api-prod01.pamdas.org` over the previous hour from the Kong proxy logs in Cloud Logging. Pick a time away from the top of the hour so the comparison in Step 5 is like for like.

- [ ] **Step 3: Switch — MUTATES PROD** (after go-ahead; run both commands together)

```bash
kubectl --context cdip-prod -n cdip-prod01 patch ingress cdip-kong-ingress --type=json \
  -p='[{"op":"replace","path":"/spec/tls/0/secretName","value":"cdip-prod01-le-tls"}]'
kubectl --context cdip-prod -n cdip-prod01 patch gateway kong --type=json -p='[
  {"op":"replace","path":"/spec/listeners/1/tls/certificateRefs/0/name","value":"cdip-prod01-le-tls"},
  {"op":"replace","path":"/spec/listeners/3/tls/certificateRefs/0/name","value":"cdip-prod01-le-tls"}]'
```

- [ ] **Step 4: Verify the served cert on both hosts, across replicas**

```bash
for h in cdip-prod01.pamdas.org cdip-api-prod01.pamdas.org; do for i in 1 2 3 4 5 6 7 8 9 10; do
  echo | openssl s_client -connect $h:443 -servername $h 2>/dev/null | openssl x509 -noout -issuer; done | sort | uniq -c; done
echo | openssl s_client -connect cdip-api-prod01.pamdas.org:443 -servername cdip-api-prod01.pamdas.org 2>/dev/null | grep "Verify return code"
kubectl --context cdip-prod -n cdip-prod01 get gateway kong -o jsonpath='{.status.conditions}{"\n"}'
```

Expected within 2 minutes: 10 of 10 Let's Encrypt on each host (a mix means a replica has not synced; wait and repeat); `Verify return code: 0 (ok)`; Gateway still `Programmed True`.

- [ ] **Step 5: Verify the consumers**

- Operator logs in at `https://cdip-prod01.pamdas.org` in a private window.
- `curl -s -o /dev/null -w '%{http_code}\n' https://cdip-api-prod01.pamdas.org/` returns the same code it did before the switch (401 without a key).
- `kubectl --context cdip-prod -n kong-ingress logs deploy/kong-kong -c proxy --since=15m | grep -i -E "ssl|handshake|certificate" | tail` shows nothing new.
- One hour later: API request count and error counts are in line with the Step 2 baseline. A drop in volume with no rise in HTTP errors is the signature of clients failing the TLS handshake; treat it as a rollback trigger.

**Rollback** (valid until 2026-12-27; after that substitute the renewed wildcard's secret name):

```bash
kubectl --context cdip-prod -n cdip-prod01 patch ingress cdip-kong-ingress --type=json \
  -p='[{"op":"replace","path":"/spec/tls/0/secretName","value":"ingress-tls-20261227"}]'
kubectl --context cdip-prod -n cdip-prod01 patch gateway kong --type=json -p='[
  {"op":"replace","path":"/spec/listeners/1/tls/certificateRefs/0/name","value":"ingress-tls-20261227"},
  {"op":"replace","path":"/spec/listeners/3/tls/certificateRefs/0/name","value":"ingress-tls-20261227"}]'
```

The Gateway is rolled back to the same secret as the Ingress on purpose; `ingress-tls-20240922` is long expired.

- [ ] **Step 6: Write `README.md`**; set the spec's `Status:` to `implemented <date>`.

---

### Task 5: Cleanup and first-renewal check

- [ ] **Step 1 (on or after 2026-12-28):** confirm nothing references the old secrets, then delete them — MUTATES PROD (after go-ahead).

```bash
kubectl --context cdip-prod -n cdip-prod01 get ingress,gateway -o yaml | grep -n "ingress-tls"
kubectl --context cdip-prod -n cdip-prod01 get secret | grep ingress-tls
```

Expected from the first command: no output. Then delete every `ingress-tls*` secret listed by the second.

- [ ] **Step 2 (about 60 days after Task 3):** confirm the first automatic renewal happened: `kubectl -n cdip-prod01 get certificate cdip-prod01` shows a `notAfter` later than the one recorded in Task 3, and both hosts serve it. Put the date in the operator's calendar when Task 3 completes.

## Suggested follow-up, not in this plan

Certificate expiry alerting for all three hostnames, since both mechanisms can now fail silently until a few weeks before expiry.
