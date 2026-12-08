# Kong TLS on cdip-prod01

Hand-applied manifests for cluster `cdip-prod01`, project `cdip-78ca`.

- cert-manager v1.21.3, Helm release `cert-manager` in namespace `cert-manager` (`cert-manager-values.yaml`).
- ClusterIssuers `letsencrypt-staging` and `letsencrypt-prod`, HTTP-01 through ingress class `kong` (`clusterissuers.yaml`).
- Certificate `cdip-prod01` in namespace `cdip-prod01` for `cdip-prod01.pamdas.org` and
  `cdip-api-prod01.pamdas.org`, secret `cdip-prod01-le-tls` (`certificate.yaml`). Issued 2026-12-08,
  expires 2027-03-08, first renewal due 2027-02-06.
- Ingress `cdip-kong-ingress` and Gateway `kong` HTTPS listeners both reference `cdip-prod01-le-tls`.

Renewal needs `/.well-known/acme-challenge/` on port 80 to keep reaching Kong for both hostnames.

Check status: `kubectl --context cdip-prod -n cdip-prod01 get certificate cdip-prod01`

Rollback: `ROLLBACK.md`. `certificate-staging.yaml` is the throwaway used to prove the challenge path; not applied.
Traffic baselines around the switch (2026-12-08 22:49 UTC): `baseline-pre-switch.txt`, `baseline-post-switch.txt`.

Design: `docs/superpowers/specs/2026-12-08-kong-prod-letsencrypt-design.md`
