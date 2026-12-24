"""Collecteur : transforme le CSV des déploiements et les mesures de Prometheus en jeu de données.

Pour chaque déploiement noté par lancer-experience.ps1, on lit dans Prometheus deux fenêtres :
  - avant : les `fenetre_avant_s` secondes qui précèdent le déploiement (état sain et stable) ;
  - après : les `fenetre_apres_s` secondes qui suivent le début du déploiement.
On calcule les mêmes mesures sur les deux fenêtres et on écrit une ligne par déploiement.

Utilisation (Prometheus doit être joignable sur localhost:9090, voir le port-forward) :
    python scripts/collecteur.py
    python scripts/collecteur.py --prometheus http://localhost:9090 --sortie donnees/jeu_de_donnees.csv

Seule la bibliothèque standard de Python est nécessaire.
"""
import argparse
import csv
import json
import math
import os
import sys
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

PAS_S = 15
MIO = 1024 * 1024
# Les mesures calculées avec rate(...[1m]) regardent 60 s en arrière : au début d'une fenêtre elles
# contiennent encore l'état précédent. On ignore donc les 60 premières secondes de ces mesures.
DELAI_RATE_S = 60

# ---------- Requêtes PromQL ----------
REQ_DEBIT = 'sum(rate(requetes_http_total[1m]))'
REQ_P95 = 'histogram_quantile(0.95, sum by (le) (rate(duree_requetes_http_secondes_bucket[1m])))'
REQ_5XX = ('(sum(rate(requetes_http_total{statut=~"5.."}[1m])) or vector(0)) '
           '/ clamp_min(sum(rate(requetes_http_total[1m])), 0.001)')
REQ_CPU = 'avg(rate(container_cpu_usage_seconds_total{namespace="etudiants", container="api"}[1m]))'
REQ_MEMOIRE = 'container_memory_working_set_bytes{namespace="etudiants", container="api"}'
REQ_REDEMARRAGES = 'kube_pod_container_status_restarts_total{namespace="etudiants", container="api"}'
REQ_ERREURS_BD = 'erreurs_bd_total{namespace="etudiants"}'
REQ_INDISPONIBLES = ('sum(kube_deployment_status_replicas_unavailable{namespace="etudiants", deployment="api"}) '
                     'or vector(0)')
REQ_PRETS = 'sum(kube_pod_status_ready{namespace="etudiants", condition="true", pod=~"api-.*"})'

MESURES = [
    "debit_moy", "p95_moy_ms", "p95_max_ms", "taux_5xx_moy", "taux_5xx_max",
    "cpu_moy", "cpu_max", "memoire_max_mo", "pente_memoire_max_mo_min",
    "redemarrages", "erreurs_bd", "pods_indisponibles_max", "pods_indisponibles_fin", "duree_indisponible_s",
    "pods_prets_min",
]


class PrometheusInjoignable(Exception):
    pass


def lire_horodatage(texte):
    return datetime.strptime(texte, "%Y-%m-%dT%H:%M:%SZ").replace(tzinfo=timezone.utc).timestamp()


def interroger(url, requete, debut, fin):
    """Renvoie la liste des séries : chacune est une liste de (temps, valeur), sans NaN."""
    parametres = urllib.parse.urlencode({
        "query": requete, "start": "%.0f" % debut, "end": "%.0f" % fin, "step": str(PAS_S),
    })
    try:
        with urllib.request.urlopen("%s/api/v1/query_range?%s" % (url, parametres), timeout=30) as reponse:
            corps = json.load(reponse)
    except urllib.error.HTTPError as erreur:
        raise RuntimeError("Prometheus a refusé la requête (%s) : %s" % (erreur.code, requete))
    except (urllib.error.URLError, OSError) as erreur:
        raise PrometheusInjoignable(str(erreur))
    if corps.get("status") != "success":
        raise RuntimeError("Réponse inattendue de Prometheus pour : %s" % requete)
    series = []
    for resultat in corps["data"]["result"]:
        points = []
        for t, v in resultat["values"]:
            x = float(v)
            if not (math.isnan(x) or math.isinf(x)):
                points.append((float(t), x))
        if points:
            series.append(points)
    return series


def moyenne(valeurs):
    return sum(valeurs) / len(valeurs) if valeurs else None


def maximum(valeurs):
    return max(valeurs) if valeurs else None


def minimum(valeurs):
    return min(valeurs) if valeurs else None


def pente(points):
    """Pente (unité par seconde) de la droite des moindres carrés ; None si trop peu de points."""
    if len(points) < 4:
        return None
    n = len(points)
    t_moy = sum(t for t, _ in points) / n
    v_moy = sum(v for _, v in points) / n
    den = sum((t - t_moy) ** 2 for t, _ in points)
    if den == 0:
        return None
    return sum((t - t_moy) * (v - v_moy) for t, v in points) / den


def augmentation_compteur(series):
    """Somme des hausses de compteurs (les remises à zéro d'un pod redémarré sont ignorées)."""
    if not series:
        return None
    total = 0.0
    for points in series:
        for (_, v1), (_, v2) in zip(points, points[1:]):
            total += max(0.0, v2 - v1)
    return total


def valeurs_serie_unique(series, a_partir_de=None):
    if not series:
        return []
    return [v for t, v in series[0] if a_partir_de is None or t >= a_partir_de]


def mesurer_fenetre(url, debut, fin):
    """Calcule toutes les mesures d'une fenêtre [debut, fin] (secondes Unix)."""
    mesures = {}
    depart = debut + DELAI_RATE_S   # début des mesures fiables pour les calculs avec rate[1m]

    debit = valeurs_serie_unique(interroger(url, REQ_DEBIT, debut, fin), depart)
    mesures["debit_moy"] = moyenne(debit)

    p95 = [v * 1000 for v in valeurs_serie_unique(interroger(url, REQ_P95, debut, fin), depart)]
    mesures["p95_moy_ms"] = moyenne(p95)
    mesures["p95_max_ms"] = maximum(p95)

    erreurs = valeurs_serie_unique(interroger(url, REQ_5XX, debut, fin), depart)
    mesures["taux_5xx_moy"] = moyenne(erreurs)
    mesures["taux_5xx_max"] = maximum(erreurs)

    cpu = valeurs_serie_unique(interroger(url, REQ_CPU, debut, fin), depart)
    mesures["cpu_moy"] = moyenne(cpu)
    mesures["cpu_max"] = maximum(cpu)

    memoire = interroger(url, REQ_MEMOIRE, debut, fin)
    mesures["memoire_max_mo"] = maximum([v / MIO for points in memoire for _, v in points])
    pentes = [pente(points) for points in memoire]
    pentes = [p * 60 / MIO for p in pentes if p is not None]   # octets/s -> Mo/min
    mesures["pente_memoire_max_mo_min"] = maximum(pentes)

    mesures["redemarrages"] = augmentation_compteur(interroger(url, REQ_REDEMARRAGES, debut, fin))
    mesures["erreurs_bd"] = augmentation_compteur(interroger(url, REQ_ERREURS_BD, debut, fin))

    indisponibles = valeurs_serie_unique(interroger(url, REQ_INDISPONIBLES, debut, fin))
    mesures["pods_indisponibles_max"] = maximum(indisponibles)
    mesures["pods_indisponibles_fin"] = indisponibles[-1] if indisponibles else None
    mesures["duree_indisponible_s"] = PAS_S * sum(1 for v in indisponibles if v > 0) if indisponibles else None
    mesures["pods_prets_min"] = minimum(valeurs_serie_unique(interroger(url, REQ_PRETS, debut, fin)))
    return mesures


def formater(valeur):
    return "" if valeur is None else "%.6g" % valeur


def lancer(arguments):
    if not os.path.exists(arguments.entree):
        print("Fichier introuvable : %s (lance d'abord lancer-experience.ps1)" % arguments.entree)
        return 1
    with open(arguments.entree, newline="", encoding="utf-8") as f:
        deploiements = list(csv.DictReader(f))
    if not deploiements:
        print("Le fichier %s ne contient aucun déploiement." % arguments.entree)
        return 1

    colonnes = ["id", "scenario", "intensite", "etiquette", "rollout"]
    for fenetre in ("avant", "apres"):
        colonnes += ["%s_%s" % (mesure, fenetre) for mesure in MESURES]

    dossier = os.path.dirname(arguments.sortie)
    if dossier and not os.path.isdir(dossier):
        os.makedirs(dossier)

    sans_donnees = 0
    with open(arguments.sortie, "w", newline="", encoding="utf-8") as sortie:
        ecrivain = csv.writer(sortie)
        ecrivain.writerow(colonnes)
        for d in deploiements:
            t_deploiement = lire_horodatage(d["debut_deploiement_utc"])
            avant = mesurer_fenetre(arguments.prometheus, t_deploiement - int(d["fenetre_avant_s"]), t_deploiement)
            apres = mesurer_fenetre(arguments.prometheus, t_deploiement, t_deploiement + int(d["fenetre_apres_s"]))
            ligne = [d["id"], d["scenario"], d["intensite"], d["etiquette"], d["rollout"]]
            ligne += [formater(avant[m]) for m in MESURES] + [formater(apres[m]) for m in MESURES]
            ecrivain.writerow(ligne)

            manque = avant["debit_moy"] is None or apres["debit_moy"] is None
            sans_donnees += 1 if manque else 0
            if manque:
                print("[%s] %s : PAS DE DONNÉES dans Prometheus pour cette période" % (d["id"], d["scenario"]))
            else:
                p95_a = avant["p95_moy_ms"]
                p95_b = apres["p95_moy_ms"]
                print("[%s] %-16s intensité %-5s débit %.1f -> %.1f req/s | p95 %s -> %s ms | 5xx max %s | erreurs BD %s | indispo fin %s (durée %s s)"
                      % (d["id"], d["scenario"], d["intensite"], avant["debit_moy"], apres["debit_moy"],
                         "?" if p95_a is None else "%.0f" % p95_a, "?" if p95_b is None else "%.0f" % p95_b,
                         formater(apres["taux_5xx_max"]) or "?", formater(apres["erreurs_bd"]) or "?",
                         formater(apres["pods_indisponibles_fin"]) or "?", formater(apres["duree_indisponible_s"]) or "?"))

    print("\n%d déploiements traités, %d sans données. Jeu de données : %s"
          % (len(deploiements), sans_donnees, arguments.sortie))
    return 0


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    analyseur = argparse.ArgumentParser(description="Construit le jeu de données à partir de Prometheus.")
    analyseur.add_argument("--prometheus", default="http://localhost:9090", help="adresse de Prometheus")
    analyseur.add_argument("--entree", default=os.path.join("donnees", "deploiements.csv"))
    analyseur.add_argument("--sortie", default=os.path.join("donnees", "jeu_de_donnees.csv"))
    arguments = analyseur.parse_args()
    try:
        return lancer(arguments)
    except PrometheusInjoignable as erreur:
        print("Prometheus est injoignable sur %s (%s)." % (arguments.prometheus, erreur))
        print("Ouvre un autre PowerShell et lance : kubectl -n monitoring port-forward svc/kube-prometheus-stack-prometheus 9090:9090")
        return 1


if __name__ == "__main__":
    sys.exit(main())
