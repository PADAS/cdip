# cdip-auth (Keycloak) on cdip-prod01

Hand-applied manifests for namespace `cdip-auth`, cluster `cdip-prod01`, project `cdip-78ca`.

TLS for `cdip-auth.pamdas.org` is a Google-managed certificate (`managed-certificate.yaml`), attached to the
Ingress by the `networking.gke.io/managed-certificates` annotation (`ingress.yaml`). Google renews it; it only
issues and renews while DNS points at this Ingress's load balancer (34.149.97.247).

Check status: `kubectl --context cdip-prod -n cdip-auth get managedcertificate keycloak`

`ingress.rollback-20261208.yaml` restores the old wildcard secret; delete it after 2026-12-27.

Design: `docs/superpowers/specs/2026-12-08-keycloak-managed-cert-design.md`
