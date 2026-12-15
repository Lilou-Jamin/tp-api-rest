import os
import requests
from fastapi import FastAPI, HTTPException, Response, Depends, Header
from typing import Literal
from pydantic import BaseModel, Field
from app.securite import verifier_token, verifier_admin
from app.netbox_client import creer_vm, modifier_statut_vm, supprimer_vm
from app.metriques import CONTENEURS, REMEDIATIONS, REGISTRE
import secrets
from prometheus_client import generate_latest, CONTENT_TYPE_LATEST


app = FastAPI(
    title="AdminAPI - Administration de conteneurs Docker",
    description="""
API REST permettant d'administrer des conteneurs Docker.

## Fonctionnalités

- Consultation des conteneurs gérés
- Création, démarrage, arrêt et suppression
- Authentification par token Bearer
- Gestion des rôles lecteur et administrateur
- Synchronisation de l'inventaire NetBox
- Auto-remédiation par webhook
- Exposition de métriques Prometheus

Seuls les conteneurs portant le label
`adminapi.managed=true` sont administrés par cette API.
    """,
    version="1.0.0"
)

DOCKER_API_URL = os.environ.get("DOCKER_API_URL", "http://127.0.0.1:2375").rstrip("/")
ETIQUETTE = "adminapi.managed"
WEBHOOK_SECRET = os.environ["WEBHOOK_SECRET"]

if not WEBHOOK_SECRET:
    raise RuntimeError("WEBHOOK_SECRET ne doit pas être vide")

def verifier_secret_webhook(
    secret_recu: str | None = Header(
        default=None,
        alias="X-Webhook-Secret"
    )
):
    if secret_recu is None or not secrets.compare_digest(
        secret_recu,
        WEBHOOK_SECRET
    ):
        raise HTTPException(
            status_code=401,
            detail="Secret webhook absent ou incorrect"
        )

@app.get(
    "/health",
    summary="Vérifier la disponibilité de l'API, savoir si elle est en bonne santé",
    tags=["Santé"]
)
def health():
    return {"status": "ok"}

@app.get(
    "/containers",
    summary="Lister les conteneurs gérés",
    tags=["Conteneurs"],
    dependencies=[Depends(verifier_token)],
    responses={
        401: {"description": "Token absent ou invalide"},
        502: {"description": "API Docker inaccessible"}
    }
)
def lister_containers():
    try:
        res = requests.get(f"{DOCKER_API_URL}/containers/json?all=true", timeout=5)
        res.raise_for_status()
        containers = res.json()
    except requests.RequestException:
        raise HTTPException(status_code=502, detail="Erreur de connexion à l'API Docker")

    resultat = []
    for c in containers:
        labels = c.get("Labels") or {}
        # Ne garder que les conteneurs avec le label adminapi.managed=true
        if labels.get(ETIQUETTE) == "true":
            nom = c["Names"][0].lstrip("/") if c.get("Names") else c["Id"][:12]
            resultat.append({
                "id": c["Id"],
                "name": nom,
                "image": c.get("Image", ""),
                "state": c.get("State", "")
            })
    return resultat

@app.get(
    "/containers/{id}",
    summary="Consulter les détails d'un conteneur géré",
    tags=["Conteneurs"],
    dependencies=[Depends(verifier_token)],
    responses={
        401: {"description": "Token absent ou invalide"},
        404: {"description": "Conteneur inconnu ou non géré"},
        502: {"description": "API Docker inaccessible"}
    }
)
def detail_container(id: str):
    try:
        res = requests.get(f"{DOCKER_API_URL}/containers/{id}/json", timeout=5)
    except requests.RequestException:
        raise HTTPException(status_code=502, detail="Erreur de connexion à l'API Docker")

    if res.status_code == 404:
        raise HTTPException(status_code=404, detail="Conteneur inconnu")

    detail = res.json()
    labels = detail.get("Config", {}).get("Labels") or {}

    # Si le conteneur n'a pas le label, le contrat exige 404 (traité comme inexistant)
    if labels.get(ETIQUETTE) != "true":
        raise HTTPException(status_code=404, detail="Conteneur non géré par l'API")

    return {
        "id": detail["Id"],
        "name": detail.get("Name", "").lstrip("/"),
        "image": detail.get("Config", {}).get("Image", ""),
        "state": detail.get("State", {}).get("Status", "")
    }

class ContainerCreate(BaseModel):
    name: str = Field(
        ...,
        pattern=r"^[a-z][a-z0-9-]*$",
        min_length=1,
        max_length=63
    )

    image: Literal[
        "nginx:alpine",
        "redis:7-alpine",
        "busybox:latest"
    ]

@app.post(
    "/containers",
    status_code=201,
    summary="Créer et démarrer un conteneur",
    tags=["Conteneurs"],
    dependencies=[Depends(verifier_admin)],
    responses={
        401: {"description": "Token absent ou invalide"},
        403: {"description": "Droits administrateur requis"},
        409: {"description": "Nom de conteneur déjà utilisé"},
        422: {"description": "Données de création invalides"},
        502: {"description": "Erreur Docker ou NetBox"}
    }
)
def creer_conteneur(donnees: ContainerCreate):

    # Vérifier si le nom est déjà utilisé
    try:
        verification = requests.get(
            f"{DOCKER_API_URL}/containers/{donnees.name}/json",
            timeout=5
        )
    except requests.RequestException:
        raise HTTPException(
            status_code=502,
            detail="Docker inaccessible"
        )

    if verification.status_code == 200:
        raise HTTPException(
            status_code=409,
            detail="Ce nom est déjà utilisé"
        )

    if verification.status_code != 404:
        raise HTTPException(
            status_code=502,
            detail="Erreur lors de la vérification du nom"
        )

    # Préparer les informations du conteneur
    configuration = {
        "Image": donnees.image,
        "Labels": {
            ETIQUETTE: "true"
        }
    }

    try:
        # Créer le conteneur Docker
        creation = requests.post(
            f"{DOCKER_API_URL}/containers/create",
            params={"name": donnees.name},
            json=configuration,
            timeout=10
        )

        if creation.status_code == 409:
            raise HTTPException(
                status_code=409,
                detail="Nom déjà utilisé"
            )

        if not creation.ok:
            raise HTTPException(
                status_code=502,
                detail="Échec de la création Docker"
            )

        nouvel_id = creation.json()["Id"]

        # Démarrer le conteneur
        demarrage = requests.post(
            f"{DOCKER_API_URL}/containers/{nouvel_id}/start",
            timeout=10
        )

        if not demarrage.ok:
            raise HTTPException(
                status_code=502,
                detail="Conteneur créé mais démarrage impossible"
            )

    except requests.RequestException:
        raise HTTPException(
            status_code=502,
            detail="Erreur de communication avec Docker"
        )

    infos = recuperer_conteneur(nouvel_id)

    try:
        creer_vm(donnees.name)
    except (requests.RequestException, RuntimeError) as erreur:
        raise HTTPException(
            status_code=502,
            detail=f"Conteneur créé dans Docker mais erreur NetBox : {erreur}"
        )

    return formater_conteneur(infos)

def recuperer_conteneur(id: str):
    try:
        reponse = requests.get(
            f"{DOCKER_API_URL}/containers/{id}/json",
            timeout=5
        )
    except requests.RequestException:
        raise HTTPException(
            status_code=502,
            detail="Impossible de contacter Docker"
        )

    if reponse.status_code == 404:
        raise HTTPException(
            status_code=404,
            detail="Conteneur introuvable"
        )

    if not reponse.ok:
        raise HTTPException(
            status_code=502,
            detail="Erreur Docker"
        )

    infos = reponse.json()
    labels = infos.get("Config", {}).get("Labels") or {}

    if labels.get(ETIQUETTE) != "true":
        raise HTTPException(
            status_code=404,
            detail="Conteneur non géré"
        )

    return infos


def formater_conteneur(infos):
    return {
        "id": infos["Id"],
        "name": infos.get("Name", "").lstrip("/"),
        "image": infos.get("Config", {}).get("Image", ""),
        "state": infos.get("State", {}).get("Status", "")
    }

@app.post(
    "/containers/{id}/stop",
    summary="Arrêter un conteneur géré",
    tags=["Conteneurs"],
    dependencies=[Depends(verifier_admin)],
    responses={
        401: {"description": "Token absent ou invalide"},
        403: {"description": "Droits administrateur requis"},
        404: {"description": "Conteneur inconnu ou non géré"},
        409: {"description": "Conteneur déjà arrêté"},
        502: {"description": "Erreur Docker ou NetBox"}
    }
)
@app.post("/containers/{id}/stop", dependencies=[Depends(verifier_admin)])
def arreter_conteneur(id: str):
    infos = recuperer_conteneur(id)

    if not infos.get("State", {}).get("Running", False):
        raise HTTPException(
            status_code=409,
            detail="Conteneur déjà arrêté"
        )

    try:
        reponse = requests.post(
            f"{DOCKER_API_URL}/containers/{id}/stop",
            timeout=15
        )
    except requests.RequestException:
        raise HTTPException(
            status_code=502,
            detail="Erreur Docker"
        )

    if reponse.status_code == 404:
        raise HTTPException(status_code=404, detail="Conteneur introuvable")

    if reponse.status_code == 304:
        raise HTTPException(status_code=409, detail="Conteneur déjà arrêté")

    if not reponse.ok:
        raise HTTPException(status_code=502, detail="Arrêt impossible")

    infos = recuperer_conteneur(id)

    try:
        modifier_statut_vm(
            infos["Name"].lstrip("/"),
            "offline"
        )
    except (requests.RequestException, RuntimeError) as erreur:
        raise HTTPException(
            status_code=502,
            detail=f"Conteneur arrêté mais synchronisation NetBox impossible : {erreur}"
        )

    return formater_conteneur(infos)

@app.post(
    "/containers/{id}/start",
    summary="Démarrer un conteneur géré",
    tags=["Conteneurs"],
    dependencies=[Depends(verifier_admin)],
    responses={
        401: {"description": "Token absent ou invalide"},
        403: {"description": "Droits administrateur requis"},
        404: {"description": "Conteneur inconnu ou non géré"},
        409: {"description": "Conteneur déjà démarré"},
        502: {"description": "Erreur Docker ou NetBox"}
    }
)
@app.post("/containers/{id}/start", dependencies=[Depends(verifier_admin)])
def demarrer_conteneur(id: str):
    infos = recuperer_conteneur(id)

    if infos.get("State", {}).get("Running", False):
        raise HTTPException(
            status_code=409,
            detail="Conteneur déjà démarré"
        )

    try:
        reponse = requests.post(
            f"{DOCKER_API_URL}/containers/{id}/start",
            timeout=10
        )
    except requests.RequestException:
        raise HTTPException(
            status_code=502,
            detail="Erreur Docker"
        )

    if reponse.status_code == 404:
        raise HTTPException(status_code=404, detail="Conteneur introuvable")

    if reponse.status_code == 304:
        raise HTTPException(status_code=409, detail="Conteneur déjà démarré")

    if not reponse.ok:
        raise HTTPException(status_code=502, detail="Démarrage impossible")

    infos = recuperer_conteneur(id)

    try:
        modifier_statut_vm(
            infos["Name"].lstrip("/"),
            "active"
        )
    except (requests.RequestException, RuntimeError) as erreur:
        raise HTTPException(
            status_code=502,
            detail=f"Conteneur démarré mais synchronisation NetBox impossible : {erreur}"
        )

    return formater_conteneur(infos)


@app.delete(
    "/containers/{id}",
    status_code=204,
    summary="Supprimer un conteneur géré",
    tags=["Conteneurs"],
    dependencies=[Depends(verifier_admin)],
    responses={
        401: {"description": "Token absent ou invalide"},
        403: {"description": "Droits administrateur requis"},
        404: {"description": "Conteneur inconnu ou non géré"},
        502: {"description": "Erreur Docker ou NetBox"}
    }
)
@app.delete("/containers/{id}", status_code=204, dependencies=[Depends(verifier_admin)])
def supprimer_conteneur(id: str):
    infos = recuperer_conteneur(id)
    nom_conteneur = infos["Name"].lstrip("/")

    try:
        reponse = requests.delete(
            f"{DOCKER_API_URL}/containers/{id}",
            params={"force": "true"},
            timeout=10
        )
    except requests.RequestException:
        raise HTTPException(
            status_code=502,
            detail="Erreur Docker"
        )

    if reponse.status_code == 404:
        raise HTTPException(
            status_code=404,
            detail="Conteneur introuvable"
        )

    if not reponse.ok:
        raise HTTPException(
            status_code=502,
            detail="Suppression impossible"
        )

    try:
        supprimer_vm(nom_conteneur)
    except (requests.RequestException, RuntimeError) as erreur:
        raise HTTPException(
            status_code=502,
            detail=f"Conteneur supprimé mais erreur NetBox : {erreur}"
        )
    return Response(status_code=204)

class Alerte(BaseModel):
    alert: Literal["container_down"]

    container: str = Field(
        ...,
        pattern=r"^[a-z][a-z0-9-]*$",
        min_length=1,
        max_length=63
    )


@app.post(
    "/webhooks/alerts",
    status_code=202,
    summary="Traiter une alerte et redémarrer un conteneur",
    tags=["Webhooks"],
    dependencies=[Depends(verifier_secret_webhook)],
    responses={
        401: {"description": "Secret webhook absent ou invalide"},
        404: {"description": "Conteneur inconnu ou non géré"},
        422: {"description": "Alerte invalide"},
        502: {"description": "Erreur Docker ou NetBox"}
    }
)
def recevoir_alerte(donnees: Alerte):
    infos = recuperer_conteneur(donnees.container)

    if infos.get("State", {}).get("Running", False):
        return {
            "message": "Le conteneur fonctionne déjà",
            "container": donnees.container
        }

    # Le conteneur est arrêté, on tente de le redémarrer
    try:
        reponse = requests.post(
            f"{DOCKER_API_URL}/containers/{infos['Id']}/start",
            timeout=10
        )

    except requests.RequestException:
        raise HTTPException(
            status_code=502,
            detail="Impossible de contacter Docker"
        )

    # Le conteneur a disparu entre la vérification et l'action
    if reponse.status_code == 404:
        raise HTTPException(
            status_code=404,
            detail="Conteneur introuvable"
        )

    # Docker peut répondre 304 s'il a déjà redémarré
    if reponse.status_code not in (204, 304):
        raise HTTPException(
            status_code=502,
            detail="Impossible de redémarrer le conteneur"
        )

    # Incrémenter uniquement si Docker a effectué le démarrage
    if reponse.status_code == 204:
        REMEDIATIONS.inc()

    # Synchroniser NetBox après le redémarrage
    try:
        creer_vm(donnees.container)

    except (requests.RequestException, RuntimeError) as erreur:
        raise HTTPException(
            status_code=502,
            detail=f"Erreur de synchronisation NetBox : {erreur}"
        )

    return {
        "message": "Conteneur redémarré automatiquement",
        "container": donnees.container
    }

@app.get(
    "/metrics",
    summary="Consulter les métriques Prometheus",
    tags=["Supervision"],
    response_class=Response,
    responses={
        200: {
            "description": "Métriques au format Prometheus",
            "content": {
                "text/plain": {
                    "schema": {"type": "string"}
                }
            }
        },
        502: {
            "description": "API Docker inaccessible"
        }
    }
)
def metrics():
    containers = lister_containers()

    etats = {"running": 0, "exited": 0}

    # Compter les conteneurs par état
    for conteneur in containers:
        etat = conteneur["state"]
        etats[etat] = etats.get(etat, 0) + 1

    CONTENEURS.clear()

    # Actualiser la gauge Prometheus
    for etat, nombre in etats.items():
        CONTENEURS.labels(state=etat).set(nombre)

    return Response(
        content=generate_latest(REGISTRE),
        media_type=CONTENT_TYPE_LATEST
    )