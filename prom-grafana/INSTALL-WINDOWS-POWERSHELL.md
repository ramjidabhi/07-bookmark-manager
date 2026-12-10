# Windows PowerShell installation — v4.0.2

1. Download `prom-grafana-v4.0.2-COMPLETE.zip` to your Downloads folder.
2. Run the PowerShell block provided with the download. It backs up the current `prom-grafana` folder, extracts the combined release, and overlays the application code while preserving your live `prometheus/`, `grafana/`, and `docker-compose.yml` configuration.
3. Run tests with the detected Python interpreter.
4. Run `project scan` against one application and inspect its detection before planning or applying.

This release does not start Docker Compose, install Prometheus/Grafana, change Kubernetes resources, or apply a project monitoring bundle during installation.
