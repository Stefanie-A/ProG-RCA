#!/usr/bin/env bash
# =============================================================================
# setup_testbed.sh
# Full testbed setup: kind cluster + Online Boutique + Litmus Chaos +
# Prometheus + OTel Collector + RCA Framework
# =============================================================================
set -euo pipefail

CLUSTER_NAME="gray-failure-rca"
ONLINE_BOUTIQUE_VERSION="v0.9.0"
LITMUS_VERSION="3.9.0"
PROMETHEUS_NAMESPACE="monitoring"
LITMUS_NAMESPACE="litmus"
RCA_NAMESPACE="default"

# Colors
RED='\033[0;31m'; GREEN='\033[0;32m'; YELLOW='\033[1;33m'; NC='\033[0m'
info()    { echo -e "${GREEN}[INFO]${NC} $*"; }
warn()    { echo -e "${YELLOW}[WARN]${NC} $*"; }
error()   { echo -e "${RED}[ERROR]${NC} $*"; exit 1; }

# -----------------------------------------------------------------------------
# 0. Prerequisites check
# -----------------------------------------------------------------------------
info "Checking prerequisites..."
for cmd in kind kubectl helm docker python3; do
  command -v "$cmd" &>/dev/null || error "'$cmd' not found. Please install it first."
done
info "All prerequisites found."

# -----------------------------------------------------------------------------
# 1. Create kind cluster
# -----------------------------------------------------------------------------
info "Creating kind cluster '$CLUSTER_NAME'..."
if kind get clusters | grep -q "^${CLUSTER_NAME}$"; then
  warn "Cluster '$CLUSTER_NAME' already exists, skipping creation."
else
  cat <<EOF | kind create cluster --name "$CLUSTER_NAME" --config=-
kind: Cluster
apiVersion: kind.x-k8s.io/v1alpha4
nodes:
  - role: control-plane
  - role: worker
  - role: worker
EOF
  info "Cluster created."
fi

kubectl config use-context "kind-${CLUSTER_NAME}"

# -----------------------------------------------------------------------------
# 2. Deploy Google Online Boutique
# -----------------------------------------------------------------------------
info "Deploying Online Boutique ${ONLINE_BOUTIQUE_VERSION}..."
kubectl create namespace $RCA_NAMESPACE --dry-run=client -o yaml | kubectl apply -f -

kubectl apply -f \
  "https://raw.githubusercontent.com/GoogleCloudPlatform/microservices-demo/\
${ONLINE_BOUTIQUE_VERSION}/release/kubernetes-manifests.yaml" \
  -n $RCA_NAMESPACE

info "Waiting for Online Boutique pods to be ready (up to 5 min)..."
kubectl wait --for=condition=ready pod \
  --selector=app=frontend \
  --timeout=300s \
  -n $RCA_NAMESPACE || warn "Some pods may still be starting."

# -----------------------------------------------------------------------------
# 3. Deploy Prometheus + kube-state-metrics
# -----------------------------------------------------------------------------
info "Deploying Prometheus stack..."
kubectl create namespace $PROMETHEUS_NAMESPACE --dry-run=client -o yaml | kubectl apply -f -

helm repo add prometheus-community https://prometheus-community.github.io/helm-charts
helm repo update

helm upgrade --install kube-prometheus-stack \
  prometheus-community/kube-prometheus-stack \
  --namespace $PROMETHEUS_NAMESPACE \
  --set prometheus.prometheusSpec.serviceMonitorSelectorNilUsesHelmValues=false \
  --set grafana.enabled=true \
  --set grafana.adminPassword=admin \
  --wait --timeout 5m

info "Prometheus deployed. Access Grafana: kubectl port-forward svc/kube-prometheus-stack-grafana 3000:80 -n $PROMETHEUS_NAMESPACE"

# -----------------------------------------------------------------------------
# 4. Deploy OTel Collector
# -----------------------------------------------------------------------------
info "Deploying OTel Collector DaemonSet..."
kubectl apply -f k8s-manifests/otel-collector.yaml -n $RCA_NAMESPACE

# -----------------------------------------------------------------------------
# 5. Deploy Litmus ChaosCenter
# -----------------------------------------------------------------------------
info "Deploying LitmusChaos ${LITMUS_VERSION}..."
kubectl create namespace $LITMUS_NAMESPACE --dry-run=client -o yaml | kubectl apply -f -

helm repo add litmuschaos https://litmuschaos.github.io/litmus-helm/
helm repo update

helm upgrade --install chaos litmuschaos/litmus \
  --namespace $LITMUS_NAMESPACE \
  --set portal.frontend.service.type=NodePort \
  --version "$LITMUS_VERSION" \
  --wait --timeout 5m

info "Litmus deployed."

# Install ChaosExperiment CRDs for the experiments we use
for experiment in pod-network-latency pod-cpu-hog pod-memory-hog pod-http-latency pod-delete; do
  kubectl apply -f \
    "https://hub.litmuschaos.io/api/chaos/${LITMUS_VERSION}?file=charts/generic/${experiment}/experiment.yaml" \
    -n $LITMUS_NAMESPACE || warn "Could not install $experiment — may already exist."
done

# Apply RBAC for our chaos experiments
kubectl apply -f k8s-manifests/rbac.yaml

# Apply ServiceAccount for Litmus
kubectl apply -f - <<EOF
apiVersion: v1
kind: ServiceAccount
metadata:
  name: litmus-admin
  namespace: $LITMUS_NAMESPACE
---
apiVersion: rbac.authorization.k8s.io/v1
kind: ClusterRoleBinding
metadata:
  name: litmus-admin-binding
roleRef:
  apiGroup: rbac.authorization.k8s.io
  kind: ClusterRole
  name: cluster-admin
subjects:
  - kind: ServiceAccount
    name: litmus-admin
    namespace: $LITMUS_NAMESPACE
EOF

# Apply our experiment definitions
info "Applying ChaosEngine definitions..."
for f in litmus/experiments/*.yaml; do
  kubectl apply -f "$f" -n $LITMUS_NAMESPACE || warn "Skipped $f"
done

# -----------------------------------------------------------------------------
# 6. Deploy Neo4j
# -----------------------------------------------------------------------------
info "Deploying Neo4j..."
helm repo add neo4j https://helm.neo4j.com/neo4j
helm repo update

helm upgrade --install neo4j neo4j/neo4j \
  --namespace $RCA_NAMESPACE \
  --set neo4j.name=neo4j \
  --set neo4j.password=password \
  --set volumes.data.mode=defaultStorageClass \
  --wait --timeout 5m || warn "Neo4j helm install failed — check if storage class is available."

# -----------------------------------------------------------------------------
# 7. Deploy RCA Framework
# -----------------------------------------------------------------------------
info "Building and deploying RCA Framework..."
docker build -t rca-framework:latest .
kind load docker-image rca-framework:latest --name "$CLUSTER_NAME"

# Create secret (replace with your actual key)
kubectl create secret generic rca-secrets \
  --from-literal=openrouter-api-key="${OPENROUTER_API_KEY:-sk-or-REPLACE_ME}" \
  --from-literal=neo4j-password=password \
  --namespace $RCA_NAMESPACE \
  --dry-run=client -o yaml | kubectl apply -f -

kubectl apply -f k8s-manifests/rca-framework.yaml -n $RCA_NAMESPACE

# -----------------------------------------------------------------------------
# 8. Seed Neo4j topology from live K8s
# -----------------------------------------------------------------------------
info "Seeding Neo4j with live K8s topology..."
sleep 15  # wait for neo4j to be ready
python3 -c "
import sys; sys.path.insert(0, '.')
from k8s.topology_sync import K8sTopologySync
sync = K8sTopologySync(namespaces=['default'])
sync.full_sync()
sync.stop()
print('Topology seeded.')
" || warn "Topology seed failed — run manually after Neo4j is ready."

# -----------------------------------------------------------------------------
# Done
# -----------------------------------------------------------------------------
echo ""
info "====================================================="
info " Testbed ready."
info "====================================================="
info " Online Boutique : kubectl port-forward svc/frontend 8080:80 -n default"
info " Prometheus      : kubectl port-forward svc/kube-prometheus-stack-prometheus 9090:9090 -n $PROMETHEUS_NAMESPACE"
info " Grafana         : kubectl port-forward svc/kube-prometheus-stack-grafana 3000:80 -n $PROMETHEUS_NAMESPACE  (admin/admin)"
info " Litmus          : kubectl port-forward svc/chaos-litmus-frontend-service 9091:9091 -n $LITMUS_NAMESPACE"
info " Neo4j Browser   : kubectl port-forward svc/neo4j 7474:7474 7687:7687 -n default"
info ""
info " Run RCA framework locally against cluster:"
info "   python main.py --mode k8s --namespaces default"
info ""
info " Run chaos workflow:"
info "   kubectl apply -f litmus/workflows/gray-failure-workflow.yaml -n $LITMUS_NAMESPACE"
info ""
info " Run RCA + chaos controller (labeled results):"
info "   python litmus/run_experiment.py"
info "====================================================="
