# Keycloak Prod Managed Certificate Rollout Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** Replace the hand-rotated `*.pamdas.org` wildcard on `cdip-auth.pamdas.org` with a self-renewing Google-managed certificate, with no interruption, before the wildcard expires on 2026-12-27.

**Architecture:** Add a `ManagedCertificate` and attach it to the existing GCE Ingress alongside the current TLS secret, so the load balancer holds both certs. Once Google reports the managed cert `Active`, remove the secret reference from the Ingress. Nothing else about the Ingress, Service or Deployment changes.

**Tech Stack:** GKE 1.35 (`cdip-prod01`, project `cdip-78ca`), GCE Ingress, `networking.gke.io/v1` `ManagedCertificate`, `kubectl`, `gcloud`, `openssl`.

**Spec:** `docs/superpowers/specs/2026-12-08-keycloak-managed-cert-design.md`

## Global Constraints

- Every `kubectl` command uses `--context cdip-prod`. Every `gcloud` command uses `--project cdip-78ca --account=chrisdo@earthranger.com`.
- This is production. Each mutating step (marked **MUTATES PROD**) needs the operator's explicit go-ahead at the time it is run; approval of this plan is not that go-ahead.
- Namespace `cdip-auth`. Ingress name `keycloak`. ManagedCertificate name `keycloak`. Domain `cdip-auth.pamdas.org`. LB IP `34.149.97.247`. Current secret `ingress-tls-20261227`.
- Do not delete, recreate or rename the Ingress, and do not touch the DNS record, at any point. Either one changes or orphans the LB IP and stalls issuance.
- Never remove `spec.tls` until the managed cert is `Active` on both the Kubernetes and GCP side.
- Do not touch the Kong ingress (`cdip-prod01/cdip-kong-ingress`), the Service type, the BackendConfig, or the v2-cluster Keycloak copy.
- Finish Task 3 by **2026-12-18**. After 2026-12-27 18:26 UTC there is no rollback cert.
- Commit only if the operator asks; the repo is on an unrelated feature branch.

## Review Focus

1. **An AAAA record that does not point at this LB.** Google validates every address the name resolves to; a stray IPv6 record leaves the cert in `FailedNotVisible` forever. Pinned by Task 1 Step 2.
2. **A CAA record added since 2026-12-08 that excludes `pki.goog` / `letsencrypt.org`.** Issuance fails with `FailedCaaChecking` or similar. Pinned by Task 1 Step 2.
3. **The Ingress controller rejects the annotation and stops syncing.** A bad sync can leave the LB stale while Kubernetes looks fine. Pinned by Task 2 Step 5 (events check, and the wildcard still being served).
4. **Kubernetes says `Active` but the LB target proxy has not picked the cert up yet.** Removing the secret in that window is the outage case. Pinned by Task 3 Step 1 (GCP-side check on the target proxy, not just the CRD status).
5. **Clients that do not trust the new chain.** Portal login and Kong OIDC validation are the two consumers that matter. Pinned by Task 3 Steps 4 and 5.

## Files

The manifests live in `keycloak/prod/`, the existing record of what prod runs (see its README). The rollback copy was a local working file at `docs/ops/cdip-auth/` and is deliberately not committed: `kubectl apply -f keycloak/prod/` would apply it. The rollback is described in `keycloak/prod/README.md` instead, which also replaces the separate README listed below.

- Create: `managed-certificate.yaml` — the `ManagedCertificate`, exactly as in the spec.
- Create: `ingress.rollback-20261208.yaml` — the live Ingress as exported before any change.
- Create: `ingress.yaml` — the live Ingress as exported after Task 3, the new state of record.
- Create: `README.md` — five lines: what these files are, that they are hand-applied, how to check cert status, link to the spec.

---

### Task 1: Preflight and rollback copy (read-only)

**Files:**
- Create: `docs/ops/cdip-auth/ingress.rollback-20261208.yaml`
- Create: `keycloak/prod/managed-certificate.yaml`

**Produces:** a rollback manifest that `kubectl apply` can restore, and the manifest Task 2 applies.

- [ ] **Step 1: Confirm the live state still matches the spec**

```bash
kubectl --context cdip-prod -n cdip-auth get ingress keycloak \
  -o jsonpath='{.spec.tls[0].secretName}{" "}{.status.loadBalancer.ingress[0].ip}{"\n"}'
kubectl --context cdip-prod -n cdip-auth get managedcertificate
```

Expected: `ingress-tls-20261227 34.149.97.247`, and `No resources found`. If either differs, stop and report.

- [ ] **Step 2: Confirm DNS will let Google validate**

```bash
dig +short A cdip-auth.pamdas.org
dig +short AAAA cdip-auth.pamdas.org
dig +short CAA cdip-auth.pamdas.org; dig +short CAA pamdas.org
```

Expected: A is exactly `34.149.97.247`; AAAA is empty; both CAA queries are empty (or include `pki.goog` and `letsencrypt.org`). Anything else: stop and report.

- [ ] **Step 3: Record the baseline cert**

```bash
echo | openssl s_client -connect cdip-auth.pamdas.org:443 -servername cdip-auth.pamdas.org 2>/dev/null \
  | openssl x509 -noout -issuer -enddate -fingerprint -sha256
```

Expected: GoDaddy issuer, `notAfter=Dec 27 18:26:41 2026 GMT`. Keep the fingerprint for Task 2 Step 5.

- [ ] **Step 4: Export the rollback copy**

Export `kubectl --context cdip-prod -n cdip-auth get ingress keycloak -o yaml` to `ingress.rollback-20261208.yaml`, then strip `status`, `metadata.uid`, `metadata.resourceVersion`, `metadata.generation`, `metadata.creationTimestamp`, `metadata.finalizers`, and every `ingress.kubernetes.io/*` annotation. What remains is name, namespace, `spec.rules` and `spec.tls`.

- [ ] **Step 5: Prove the rollback copy applies cleanly**

```bash
kubectl --context cdip-prod apply --dry-run=server -f docs/ops/cdip-auth/ingress.rollback-20261208.yaml
kubectl --context cdip-prod diff -f docs/ops/cdip-auth/ingress.rollback-20261208.yaml
```

Expected: `ingress.networking.k8s.io/keycloak configured (server dry run)`, and a diff that touches nothing under `spec`.

- [ ] **Step 6: Write `managed-certificate.yaml`** with the manifest from the spec's Design section, and dry-run it:

```bash
kubectl --context cdip-prod apply --dry-run=server -f keycloak/prod/managed-certificate.yaml
```

Expected: `managedcertificate.networking.gke.io/keycloak created (server dry run)`.

---

### Task 2: Attach the managed cert alongside the wildcard

**Consumes:** `managed-certificate.yaml`, the baseline fingerprint from Task 1.
**Produces:** a `ManagedCertificate` in `Active` state attached to the LB.

- [ ] **Step 1: Get the operator's go-ahead for Steps 2 and 3.**

- [ ] **Step 2: Create the certificate — MUTATES PROD**

```bash
kubectl --context cdip-prod apply -f keycloak/prod/managed-certificate.yaml
```

- [ ] **Step 3: Annotate the Ingress — MUTATES PROD**

```bash
kubectl --context cdip-prod -n cdip-auth annotate ingress keycloak \
  networking.gke.io/managed-certificates=keycloak
```

- [ ] **Step 4: Confirm provisioning started**

```bash
kubectl --context cdip-prod -n cdip-auth get managedcertificate keycloak \
  -o jsonpath='{.status.certificateStatus}{" "}{.status.domainStatus}{"\n"}'
```

Expected within about 5 minutes: `Provisioning` with domain status `Provisioning`. If the status is empty after 10 minutes, the controller has not picked it up: go to Step 5's events check.

- [ ] **Step 5: Confirm the Ingress is healthy and still serving**

```bash
kubectl --context cdip-prod -n cdip-auth describe ingress keycloak | sed -n '/Events/,$p'
kubectl --context cdip-prod -n cdip-auth get ingress keycloak \
  -o jsonpath='{.metadata.annotations.ingress\.kubernetes\.io/ssl-cert}{"\n"}'
curl -s -o /dev/null -w '%{http_code}\n' https://cdip-auth.pamdas.org/auth/realms/master
```

Expected: no `Warning` or `Sync` error events; the `ssl-cert` annotation now lists two certs (the `k8s2-cr-…` one and an `mcrt-…` one); curl prints `200`. Re-run the Task 1 Step 3 command: the cert served is the baseline fingerprint or the new managed one, never an error.

If there is a sync error: remove the annotation (`kubectl … annotate ingress keycloak networking.gke.io/managed-certificates-`), confirm 200, stop and report.

- [ ] **Step 6: Wait for `Active`**

Poll the Step 4 command every 10 minutes. Expected: `Active` / `Active` within 15 to 60 minutes.

- `FailedNotVisible` for more than 2 hours: re-run Task 1 Step 2; do not proceed.
- Any other `Failed*` status: stop and report the full `kubectl describe managedcertificate keycloak` output. The wildcard keeps serving; there is no urgency to roll back.

---

### Task 3: Remove the wildcard from the Ingress

**Consumes:** `Active` managed cert from Task 2; `ingress.rollback-20261208.yaml`.
**Produces:** Ingress serving only the managed cert; `ingress.yaml` as the state of record.

- [ ] **Step 1: Confirm the cert is live on the GCP side, not just in Kubernetes**

```bash
gcloud compute ssl-certificates list --project cdip-78ca --account=chrisdo@earthranger.com \
  --format="table(name,type,managed.status,managed.domainStatus,expireTime)"
gcloud compute target-https-proxies describe k8s2-ts-gvsz6c3a-cdip-auth-keycloak-f5lp3n2w \
  --project cdip-78ca --account=chrisdo@earthranger.com --format="value(sslCertificates)"
```

Expected: an `mcrt-…` cert, `MANAGED`, `ACTIVE`, domain `cdip-auth.pamdas.org: ACTIVE`; and the target proxy lists both that cert and `k8s2-cr-gvsz6c3a-…`. If the proxy does not list the `mcrt-…` cert, wait and re-check. Do not continue without it.

- [ ] **Step 2: Get the operator's go-ahead for Step 3.**

- [ ] **Step 3: Remove `spec.tls` — MUTATES PROD**

```bash
kubectl --context cdip-prod -n cdip-auth patch ingress keycloak --type=json \
  -p='[{"op":"remove","path":"/spec/tls"}]'
```

- [ ] **Step 4: Verify the served cert**

```bash
echo | openssl s_client -connect cdip-auth.pamdas.org:443 -servername cdip-auth.pamdas.org 2>/dev/null \
  | openssl x509 -noout -subject -issuer -dates -ext subjectAltName
echo | openssl s_client -connect cdip-auth.pamdas.org:443 -servername cdip-auth.pamdas.org 2>/dev/null \
  | grep "Verify return code"
```

Expected (allow up to 10 minutes for the LB to settle, re-running until stable): SAN `DNS:cdip-auth.pamdas.org`, issuer is not GoDaddy, `notBefore` is recent, and `Verify return code: 0 (ok)`.

- [ ] **Step 5: Verify the consumers**

```bash
curl -s -o /dev/null -w '%{http_code}\n' https://cdip-auth.pamdas.org/auth/realms/master
curl -s https://cdip-auth.pamdas.org/auth/realms/cdip-prod/.well-known/openid-configuration | head -c 200
kubectl --context cdip-prod -n kong-ingress logs deploy/kong-kong -c proxy --since=15m \
  | grep -i -E "ssl|certificate|handshake|x509" | tail -20
```

Expected: `200`; the discovery document JSON for realm `cdip-prod`; no new TLS or certificate errors in Kong beyond its normal OIDC noise. Then have the operator log in to `https://cdip-prod01.pamdas.org` through Keycloak in a private browser window and confirm it works.

**Rollback if Step 4 or 5 fails:**

```bash
kubectl --context cdip-prod apply -f docs/ops/cdip-auth/ingress.rollback-20261208.yaml
```

Then confirm the GoDaddy cert is served again and report. Leave the `ManagedCertificate` and annotation in place; they are harmless next to the secret.

- [ ] **Step 6: Confirm the old LB cert is gone**

Re-run the Step 1 `ssl-certificates list`. Expected: only the `mcrt-…` cert remains; `k8s2-cr-gvsz6c3a-…` has been garbage-collected (can take a few minutes).

- [ ] **Step 7: Record the new state**

Export the live Ingress to `keycloak/prod/ingress.yaml`, stripped the same way as Task 1 Step 4 but keeping the `networking.gke.io/managed-certificates` annotation. Write `docs/ops/cdip-auth/README.md` as described under Files. Update the spec's `Status:` line to `implemented <date>`.

---

### Task 4: Cleanup after the wildcard expires (on or after 2026-12-28)

- [ ] **Step 1: Confirm the managed cert is still `Active`** (Task 2 Step 4 command) and still served (Task 3 Step 4).

- [ ] **Step 2: Confirm nothing else in the namespace uses the old secrets**

```bash
kubectl --context cdip-prod -n cdip-auth get ingress,deploy -o yaml | grep -n "ingress-tls-"
```

Expected: no output.

- [ ] **Step 3: Get the operator's go-ahead, then delete the three secrets — MUTATES PROD**

```bash
kubectl --context cdip-prod -n cdip-auth delete secret \
  ingress-tls-20250727 ingress-tls-20260718 ingress-tls-20261227
```

- [ ] **Step 4: Delete `docs/ops/cdip-auth/ingress.rollback-20261208.yaml`**; it references a secret that no longer exists.

---

## Not in this plan

The Kong ingress `cdip-prod01/cdip-kong-ingress` (`cdip-prod01.pamdas.org`, `cdip-api-prod01.pamdas.org`) uses a secret of the same name in its own namespace and expires the same day. It needs its own decision and plan before 2026-12-27.
