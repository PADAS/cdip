# Keycloak prod TLS: move from wildcard secret to a Google-managed certificate

Date: 2026-12-08
Status: implemented 2026-12-08 (old secrets still to be deleted after 2026-12-27)

## Intent

`cdip-auth.pamdas.org` (Keycloak, namespace `cdip-auth`, cluster `cdip-prod01`, project `cdip-78ca`)
serves a hand-uploaded GoDaddy `*.pamdas.org` wildcard cert that someone has to rotate by hand.
The current one expires **2026-12-27 18:26 UTC**. We want the cert to issue and renew itself, as the
Gundi v2 services under `gundiservice.org` do.

## Goals

- Keycloak's public cert is issued and renewed automatically, with no human step.
- Cut over with no interruption to logins or token validation.
- Done and verified well before 2026-12-27.

## Non-goals

- The Kong ingress in the same cluster (`cdip-prod01.pamdas.org`, `cdip-api-prod01.pamdas.org`).
  See "Not covered" below: it shares the expiring wildcard and needs its own answer.
- The dormant Keycloak copy in the v2 cluster (0 replicas, ingress at 136.81.178.145).
- The Service `type: LoadBalancer` exposure and master-realm lockdown
  (`docs/ideation/2026-09-30-keycloak-master-realm-lockdown.md`).
- Moving these hand-applied manifests into Terraform or Helm.

## Anti-goals

- Any window where the load balancer has no valid cert for `cdip-auth.pamdas.org`.
- Adding a new long-lived controller to a cluster we intend to leave.

## Current state (verified 2026-12-08)

- Ingress `cdip-auth/keycloak`: GCE class, external HTTPS LB at `34.149.97.247`, ports 80 and 443,
  `spec.tls` -> secret `ingress-tls-20261227`. DNS A record for `cdip-auth.pamdas.org` points at that IP.
- The only LB cert in the project is the self-managed one synced from that secret.
- The cluster (GKE 1.35) has the `ManagedCertificate` CRD (`networking.gke.io/v1`); none are defined.
  cert-manager is not installed.
- `pamdas.org` DNS is in Route53; there are no CAA records, so any CA may issue.
- Manifests are hand-applied with `kubectl` (no Terraform owner); `keycloak/prod/` in this repo is the record for the Deployment, Service and BackendConfig, but did not yet include the Ingress.

## Approaches

1. **Google-managed certificate via `ManagedCertificate` (chosen).** One new resource and one
   annotation on the existing Ingress. Google issues and renews (from Google Trust Services or
   Let's Encrypt), validating through the load balancer the hostname already points at. It can be
   attached alongside the existing secret, so the swap has no gap. Trade-off: a cert only issues
   while DNS points at this LB, so it cannot be pre-provisioned on a different LB before a future
   cluster move. Accepted, because Keycloak is staying in `cdip-prod01`.
2. **cert-manager + Let's Encrypt, as in v2.** Same tooling as `gundiservice.org`. Rejected: it means
   installing and maintaining cert-manager on the legacy cluster, and HTTP-01 is awkward with GCE
   ingress (solver ingress vs. edit-in-place), or else DNS-01 needs AWS credentials for Route53
   stored in the cluster.
3. **Buy/renew the wildcard again.** Rejected: it is the manual process we are trying to leave.

## Design

New resource:

```yaml
apiVersion: networking.gke.io/v1
kind: ManagedCertificate
metadata:
  name: keycloak
  namespace: cdip-auth
spec:
  domains:
    - cdip-auth.pamdas.org
```

Ingress change, phase 1 (add, keep the secret):

```yaml
metadata:
  annotations:
    networking.gke.io/managed-certificates: keycloak
```

Ingress change, phase 2 (after the managed cert is `Active`): remove the `spec.tls` block.

### Rollout

1. Save the current Ingress YAML as the rollback copy.
2. Apply the `ManagedCertificate`; add the annotation to the Ingress. The LB now holds both certs.
3. Wait for `kubectl -n cdip-auth get managedcertificate keycloak` to report `Active`
   (typically 15 to 60 minutes). If it sits in `Provisioning` with a `FailedNotVisible` domain status
   for more than a few hours, stop and investigate; the wildcard keeps serving meanwhile.
4. Remove `spec.tls` from the Ingress.
5. Verify (below). Leave secret `ingress-tls-20261227` in the namespace until it expires, then
   delete it and the two older `ingress-tls-*` secrets.

### Verification

- `openssl s_client -connect cdip-auth.pamdas.org:443 -servername cdip-auth.pamdas.org` shows a
  cert with SAN `cdip-auth.pamdas.org`, not issued by GoDaddy, with a fresh validity window.
- `gcloud compute ssl-certificates list --project cdip-78ca` shows one `MANAGED` cert, `ACTIVE`,
  and the self-managed one gone after step 4.
- `https://cdip-auth.pamdas.org/auth/realms/master` returns 200; a portal login through Keycloak
  works; Kong's OIDC token validation shows no new errors.

### Rollback

Re-apply the saved Ingress (restores `spec.tls` with the wildcard secret). Valid until 2026-12-27.
After that date there is no fallback cert, which is why this should be done with margin.

## Risks

- **Issuer change.** Clients will see a Google Trust Services (or Let's Encrypt) chain instead of
  GoDaddy. Fine for standard trust stores; a client that pinned the GoDaddy chain would break.
  None are known.
- **Provisioning depends on DNS and the LB staying put.** Changing the A record or recreating the
  Ingress (new IP) during provisioning will stall issuance.
- **Renewal has the same dependency.** If Keycloak later moves to another LB, the cert has to be
  provisioned there after the DNS flip, or that move needs a different cert plan.

## Not covered, but urgent

The Kong ingress `cdip-prod01/cdip-kong-ingress` (`cdip-prod01.pamdas.org`,
`cdip-api-prod01.pamdas.org`) uses the same secret name, `ingress-tls-20261227`, and so the same
2026-12-27 expiry. Kong terminates TLS itself, so a `ManagedCertificate` does not apply there. It
needs a separate decision (renewed wildcard, or cert-manager) before the 27th.

## Left to the builder

- Whether to apply with `kubectl apply` of full manifests or `kubectl annotate` / `patch`.
- Where the applied YAML is kept afterwards. (Outcome: `keycloak/prod/`, alongside the existing prod manifests.)
