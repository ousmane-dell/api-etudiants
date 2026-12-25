"""Étape de décision de la chaîne CI/CD : un déploiement est-il normal ou suspect ?

Le script lit dans Prometheus les mesures d'avant et d'après le déploiement, calcule les mêmes variables que
pendant l'entraînement, interroge le détecteur sauvegardé par analyse.py, puis rend un verdict.
En cas d'anomalie il peut annuler le déploiement (retour à la version précédente).

Utilisation (Prometheus doit être joignable sur localhost:9090) :
    py scripts\\verifier_deploiement.py --debut 2026-12-24T16:00:00Z --attendre --rollback
    py scripts\\verifier_deploiement.py --depuis 200

Code de sortie : 0 = déploiement normal, 1 = anomalie détectée, 2 = erreur technique.
Un pipeline CI/CD peut donc s'appuyer directement sur ce code de sortie.
"""
import argparse
import os
import subprocess
import sys
import time

import joblib
import numpy as np
import pandas as pd

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import collecteur                                    # noqa: E402  (lecture de Prometheus)
from analyse import construire_variables             # noqa: E402  (mêmes variables qu'à l'entraînement)


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    p = argparse.ArgumentParser(description="Verdict sur un déploiement : normal ou suspect.")
    groupe = p.add_mutually_exclusive_group(required=True)
    groupe.add_argument("--debut", help="début du déploiement, au format 2026-12-24T16:00:00Z (UTC)")
    groupe.add_argument("--depuis", type=int, help="le déploiement a commencé il y a N secondes")
    p.add_argument("--fenetre-avant", type=int, default=180, help="secondes observées avant le déploiement")
    p.add_argument("--fenetre-apres", type=int, default=180, help="secondes observées après le début du déploiement")
    p.add_argument("--attendre", action="store_true", help="attendre la fin de la fenêtre d'observation")
    p.add_argument("--rollback", action="store_true", help="annuler le déploiement en cas d'anomalie")
    p.add_argument("--prometheus", default="http://localhost:9090")
    p.add_argument("--modele", default=os.path.join("modele", "detecteur.joblib"))
    a = p.parse_args()

    if not os.path.exists(a.modele):
        print("Modèle introuvable : %s (lance d'abord analyse.py)" % a.modele)
        return 2
    sauvegarde = joblib.load(a.modele)

    t0 = collecteur.lire_horodatage(a.debut) if a.debut else time.time() - a.depuis
    fin_observation = t0 + a.fenetre_apres
    if time.time() < fin_observation:
        if not a.attendre:
            print("La fenêtre d'observation n'est pas terminée (reste %d s). Utilise --attendre." % (fin_observation - time.time()))
            return 2
        print("Observation en cours, attente de %d s..." % (fin_observation - time.time()))
        time.sleep(max(0, fin_observation - time.time()) + 20)   # marge pour la dernière collecte de Prometheus

    try:
        avant = collecteur.mesurer_fenetre(a.prometheus, t0 - a.fenetre_avant, t0)
        apres = collecteur.mesurer_fenetre(a.prometheus, t0, fin_observation)
    except collecteur.PrometheusInjoignable as erreur:
        print("Prometheus est injoignable sur %s (%s)." % (a.prometheus, erreur))
        return 2

    ligne = {m + "_avant": avant[m] for m in collecteur.MESURES}
    ligne.update({m + "_apres": apres[m] for m in collecteur.MESURES})
    variables = sauvegarde["variables"]
    X = construire_variables(pd.DataFrame([ligne]).astype(float))[variables]
    B = (sauvegarde["imputeur"].transform(X) - sauvegarde["moyenne"]) / sauvegarde["echelle"]
    score = float(-sauvegarde["modele"].score_samples(B)[0])
    anomalie = score > sauvegarde["seuil"]

    print("\n=== Verdict sur le déploiement ===")
    print("Détecteur : %s | score d'anomalie %.2f | seuil %.2f" % (sauvegarde["nom"], score, sauvegarde["seuil"]))
    print("Écarts les plus forts (en échelles de variation normale) :")
    for i in np.argsort(-np.abs(B[0]))[:3]:
        print("  - %-30s valeur %s, écart %.1f" % (variables[i], "%.4g" % X.iloc[0, i] if not np.isnan(X.iloc[0, i]) else "?", B[0, i]))
    if not anomalie:
        print("RÉSULTAT : déploiement NORMAL, il est validé.")
        return 0
    print("RÉSULTAT : déploiement SUSPECT.")
    if a.rollback:
        print("Annulation du déploiement (retour à la version précédente)...")
        sous = subprocess.run(["kubectl", "-n", "etudiants", "rollout", "undo", "deployment/api"])
        if sous.returncode == 0:
            subprocess.run(["kubectl", "-n", "etudiants", "rollout", "status", "deployment/api", "--timeout=180s"])
        else:
            print("L'annulation a échoué : vérifie kubectl.")
    return 1


if __name__ == "__main__":
    sys.exit(main())
