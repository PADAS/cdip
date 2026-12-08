# Rollback: Kong TLS on cdip-prod01

Pre-change state (2026-12-08):
- Ingress `cdip-prod01/cdip-kong-ingress` `spec.tls[0].secretName`: `ingress-tls-20261227`
- Gateway `cdip-prod01/kong` listeners 1 and 3 (`*-https`) `certificateRefs[0].name`: `ingress-tls-20240922` (expired; roll back to `ingress-tls-20261227` instead)

Valid until 2026-12-27 18:26 UTC. After that, substitute the renewed wildcard's secret name.

```bash
kubectl --context cdip-prod -n cdip-prod01 patch ingress cdip-kong-ingress --type=json \
  -p='[{"op":"replace","path":"/spec/tls/0/secretName","value":"ingress-tls-20261227"}]'
kubectl --context cdip-prod -n cdip-prod01 patch gateway kong --type=json -p='[
  {"op":"replace","path":"/spec/listeners/1/tls/certificateRefs/0/name","value":"ingress-tls-20261227"},
  {"op":"replace","path":"/spec/listeners/3/tls/certificateRefs/0/name","value":"ingress-tls-20261227"}]'
```
