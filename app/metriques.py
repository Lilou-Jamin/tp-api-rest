
from prometheus_client import Gauge, Counter, CollectorRegistry


REGISTRE = CollectorRegistry()


# Nombre de conteneurs gérés, par état
CONTENEURS = Gauge(
    "adminapi_containers",
    "Nombre de conteneurs geres par etat",
    ["state"],
    registry=REGISTRE
)


# Nombre de redémarrages automatiques
REMEDIATIONS = Counter(
    "adminapi_remediations_total",
    "Nombre de redemarrages automatiques par webhook",
    registry=REGISTRE
)


# Initialisation des états obligatoires
CONTENEURS.labels(state="running").set(0)
CONTENEURS.labels(state="exited").set(0)
