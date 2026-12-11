helm repo add traefik https://traefik.github.io/charts
helm repo update
helm upgrade --install traefik traefik/traefik --version 43.1.0 -f ingress/values.yaml -n traefik --create-namespace
