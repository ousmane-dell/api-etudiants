"""Analyse : entraîne des détecteurs d'anomalies et les compare à des méthodes de référence.

Entrée : donnees/jeu_de_donnees.csv (produit par collecteur.py), une ligne par déploiement.
Sorties : dossier resultats/ (tableaux CSV et figures PNG) et modele/detecteur.joblib.

Protocole :
  - Les détecteurs (Isolation Forest, One-Class SVM, LOF) et la méthode statistique (z-score robuste)
    sont entraînés UNIQUEMENT sur des déploiements normaux. Les anomalies ne servent qu'au test.
  - Les déploiements normaux sont répartis au hasard : 70 % pour l'entraînement, 30 % pour le test.
    On répète 30 fois avec des tirages différents et on donne la moyenne et l'écart-type.
  - Les seuils fixes sont choisis a priori (pratiques usuelles d'exploitation et limites du conteneur),
    sans aucun réglage sur les données.
  - Le seuil de décision des détecteurs est calibré sur l'entraînement avec des scores « hors échantillon »
    (validation croisée sur les normaux) : on vise environ 5 % de faux positifs. Calibrer sur les scores des données
    qui ont servi à entraîner le modèle sous-estimerait les faux positifs sur de nouveaux déploiements.

Utilisation :
    py scripts\\analyse.py
"""
import argparse
import os
import sys
import warnings

import joblib
import matplotlib
import numpy as np
import pandas as pd

matplotlib.use("Agg")
import matplotlib.pyplot as plt
from sklearn.ensemble import IsolationForest
from sklearn.impute import SimpleImputer
from sklearn.metrics import roc_auc_score
from sklearn.neighbors import LocalOutlierFactor
from sklearn.svm import OneClassSVM

GRAINE = 42
NB_TIRAGES = 30
PART_ENTRAINEMENT = 0.7
TAUX_FAUX_POSITIFS_CIBLE = 0.05
SEUIL_Z = 3.5   # z-score modifié (Iglewicz et Hoaglin) : seuil usuel de 3,5

# Seuils fixes, choisis a priori. Limites du conteneur de l'API : 0,5 cœur et 256 Mo.
SEUILS_FIXES = [
    ("p95_moy_ms_apres", 300, "latence p95 supérieure à 300 ms"),
    ("taux_5xx_max_apres", 0.05, "plus de 5 % d'erreurs 5xx"),
    ("cpu_max_apres", 0.4, "CPU supérieur à 80 % de la limite"),
    ("memoire_max_mo_apres", 205, "mémoire supérieure à 80 % de la limite"),
    ("redemarrages_apres", 0, "au moins un redémarrage"),
    ("pods_indisponibles_fin_apres", 0, "pod indisponible en fin d'observation"),
    ("erreurs_bd_apres", 5, "plus de 5 erreurs de base de données"),
]

# Plus petite variation qui a un sens pour l'exploitation, pour chaque variable. Sert de plancher à l'échelle :
# sans lui, une variable toujours nulle sur les déploiements normaux (taux d'erreurs, redémarrages...) aurait une
# échelle de zéro et toute valeur non nulle donnerait un écart infini ou, à l'inverse, serait ignorée.
PLANCHERS = {
    "ecart_p95_ms": 1.0, "rapport_p95": 0.05,
    "taux_5xx_moy_apres": 0.005, "taux_5xx_max_apres": 0.005,
    "ecart_cpu_moy": 0.005, "cpu_max_apres": 0.01,
    "pente_memoire_apres": 1.0,
    "redemarrages_apres": 0.5, "erreurs_bd_apres": 1.0,
    "pods_indisponibles_fin_apres": 0.5, "duree_indisponible_s_apres": 10.0,
    "ecart_debit": 0.1,
}
BRUIT_ENTRAINEMENT = 0.3   # bruit de mesure minimal (en unités de plancher) ajouté à l'entraînement des modèles


def construire_variables(df):
    """Variables décrivant un déploiement : écarts entre après et avant, et valeurs observées après."""
    X = pd.DataFrame(index=df.index)
    X["ecart_p95_ms"] = df["p95_moy_ms_apres"] - df["p95_moy_ms_avant"]
    X["rapport_p95"] = df["p95_moy_ms_apres"] / df["p95_moy_ms_avant"].clip(lower=1)
    X["taux_5xx_moy_apres"] = df["taux_5xx_moy_apres"]
    X["taux_5xx_max_apres"] = df["taux_5xx_max_apres"]
    X["ecart_cpu_moy"] = df["cpu_moy_apres"] - df["cpu_moy_avant"]
    X["cpu_max_apres"] = df["cpu_max_apres"]
    # v3 : variables indépendantes de l'âge des pods (MARQUEUR-V3).
    # Pendant l'entraînement, la fenêtre « avant » portait sur des pods vieux de 3 minutes, dont la mémoire grossit
    # encore au démarrage. En exploitation, ces pods sont vieux et stables : un écart « après moins avant » sur la
    # mémoire n'aurait pas le même sens. On garde donc seulement la pente de la mémoire APRÈS le déploiement,
    # où les pods sont toujours neufs.
    X["pente_memoire_apres"] = df["pente_memoire_max_mo_min_apres"]
    X["redemarrages_apres"] = df["redemarrages_apres"]
    X["erreurs_bd_apres"] = df["erreurs_bd_apres"]
    X["pods_indisponibles_fin_apres"] = df["pods_indisponibles_fin_apres"]
    X["duree_indisponible_s_apres"] = df["duree_indisponible_s_apres"]
    X["ecart_debit"] = df["debit_moy_apres"] - df["debit_moy_avant"]
    return X.replace([np.inf, -np.inf], np.nan)


def libelle_condition(scenario, intensite):
    i = float(intensite)
    if scenario == "latence":
        return "latence %g ms" % i
    if scenario == "erreurs":
        return "erreurs %g %%" % (i * 100)
    if scenario == "fuite_memoire":
        return "fuite mémoire %g Ko" % i
    if scenario == "cpu":
        return "CPU %g ms" % i
    if scenario == "bd_inaccessible":
        return "base inaccessible"
    return "normal"


# ---------- Méthodes ----------
def methode_seuils(df_test, **_):
    alerte = np.zeros(len(df_test), dtype=bool)
    for colonne, seuil, _texte in SEUILS_FIXES:
        alerte |= (df_test[colonne].fillna(0) > seuil).to_numpy()
    return alerte, None


def preparer(X_train, X_test):
    imputeur = SimpleImputer(strategy="median", keep_empty_features=True).fit(X_train)
    A, B = imputeur.transform(X_train), imputeur.transform(X_test)
    return imputeur, A, B


def scorer_zscore(A_fit, B, colonnes):
    """Écart maximal (en échelles robustes) entre un déploiement et la médiane des déploiements normaux."""
    med = np.median(A_fit, axis=0)
    mad = np.median(np.abs(A_fit - med), axis=0)
    std = A_fit.std(axis=0)
    plancher = np.array([PLANCHERS.get(c, 1e-6) for c in colonnes])
    echelle = np.maximum(np.where(mad > 0, 1.4826 * mad, std), plancher)
    return np.max(np.abs(B - med) / echelle, axis=1)


def normaliser(A, colonnes):
    """Moyenne et échelle de chaque variable, avec le plancher d'échelle."""
    plancher = np.array([PLANCHERS.get(c, 1e-6) for c in colonnes])
    return A.mean(axis=0), np.maximum(A.std(axis=0), plancher)


def entrainer(construire, A):
    """Entraîne sur des données normalisées, avec un bruit de mesure minimal pour que les arbres et les
    voisinages voient une étendue même sur les variables constantes."""
    bruit = np.random.default_rng(GRAINE).normal(0, BRUIT_ENTRAINEMENT, A.shape)
    return construire(len(A)).fit(A + bruit)


def scorer_modele(construire):
    def scorer(A_fit, B, colonnes):
        moyenne, echelle = normaliser(A_fit, colonnes)
        modele = entrainer(construire, (A_fit - moyenne) / echelle)
        return -modele.score_samples((B - moyenne) / echelle)   # plus haut = plus anormal
    return scorer


def seuil_hors_echantillon(scorer, A, colonnes, taux, plis=5):
    """Seuil au quantile (1 - taux) des scores de déploiements normaux jamais vus par le modèle qui les note."""
    ordre = np.random.default_rng(GRAINE).permutation(len(A))
    scores = np.empty(len(A))
    for morceau in np.array_split(ordre, plis):
        reste = np.setdiff1d(ordre, morceau)
        scores[morceau] = scorer(A[reste], A[morceau], colonnes)
    return float(np.quantile(scores, 1 - taux))


def methode_zscore_conventionnel(X_train, X_test, **_):
    _, A, B = preparer(X_train, X_test)
    score = scorer_zscore(A, B, X_train.columns)
    return score > SEUIL_Z, score


def fabrique_calibree(scorer):
    def methode(X_train, X_test, **_):
        _, A, B = preparer(X_train, X_test)
        seuil = seuil_hors_echantillon(scorer, A, X_train.columns, TAUX_FAUX_POSITIFS_CIBLE)
        score_test = scorer(A, B, X_train.columns)
        return score_test > seuil, score_test
    return methode


MODELES = {
    "Isolation Forest": lambda n: IsolationForest(n_estimators=200, random_state=GRAINE),
    "One-Class SVM": lambda n: OneClassSVM(kernel="rbf", gamma="scale", nu=TAUX_FAUX_POSITIFS_CIBLE),
    "LOF": lambda n: LocalOutlierFactor(n_neighbors=min(10, n - 1), novelty=True),
}

METHODES = {
    "Seuils fixes": methode_seuils,
    "Z-score (seuil 3,5)": methode_zscore_conventionnel,
    "Z-score calibré": fabrique_calibree(scorer_zscore),
}
for nom, construire in MODELES.items():
    METHODES[nom] = fabrique_calibree(scorer_modele(construire))


def metriques(y_vrai, y_pred, score):
    tp = int(np.sum(y_pred & (y_vrai == 1)))
    fp = int(np.sum(y_pred & (y_vrai == 0)))
    fn = int(np.sum(~y_pred & (y_vrai == 1)))
    tn = int(np.sum(~y_pred & (y_vrai == 0)))
    precision = tp / (tp + fp) if tp + fp else 0.0
    rappel = tp / (tp + fn) if tp + fn else 0.0
    f1 = 2 * precision * rappel / (precision + rappel) if precision + rappel else 0.0
    fpr = fp / (fp + tn) if fp + tn else 0.0
    auc = roc_auc_score(y_vrai, score) if score is not None else np.nan
    return {"precision": precision, "rappel": rappel, "f1": f1, "taux_faux_positifs": fpr, "auc": auc,
            "exactitude_equilibree": 0.5 * (rappel + 1 - fpr)}


def lancer(arguments):
    if not os.path.exists(arguments.entree):
        print("Fichier introuvable : %s (lance d'abord collecteur.py)" % arguments.entree)
        return 1
    df = pd.read_csv(arguments.entree)
    df = df.reset_index(drop=True)
    y = (df["etiquette"] == "anomalie").astype(int).to_numpy()
    idx_normaux, idx_anomalies = np.where(y == 0)[0], np.where(y == 1)[0]
    if len(idx_normaux) < 10 or len(idx_anomalies) < 1:
        print("Données insuffisantes : %d normaux, %d anomalies (il faut au moins 10 normaux)." % (len(idx_normaux), len(idx_anomalies)))
        return 1
    print("Jeu de données : %d déploiements (%d normaux, %d anomalies)" % (len(df), len(idx_normaux), len(idx_anomalies)))

    X = construire_variables(df)
    conditions = np.array([libelle_condition(s, i) for s, i in zip(df["scenario"], df["intensite"])])
    ordre_scenarios = ["latence", "erreurs", "fuite_memoire", "cpu", "bd_inaccessible"]
    paires = sorted({(sc, float(it)) for sc, it in zip(df["scenario"].iloc[idx_anomalies], df["intensite"].iloc[idx_anomalies])},
                    key=lambda p: (ordre_scenarios.index(p[0]) if p[0] in ordre_scenarios else 99, p[1]))
    ordre_conditions = [libelle_condition(sc, it) for sc, it in paires]

    rng = np.random.default_rng(GRAINE)
    par_methode = {nom: [] for nom in METHODES}
    par_condition = {nom: {c: [] for c in ordre_conditions} for nom in METHODES}

    for _ in range(arguments.tirages):
        permutation = rng.permutation(idx_normaux)
        n_train = int(round(PART_ENTRAINEMENT * len(permutation)))
        train, test_normaux = permutation[:n_train], permutation[n_train:]
        test = np.concatenate([test_normaux, idx_anomalies])
        for nom, methode in METHODES.items():
            with warnings.catch_warnings():
                warnings.simplefilter("ignore")
                prediction, score = methode(X_train=X.iloc[train], X_test=X.iloc[test], df_test=df.iloc[test])
            par_methode[nom].append(metriques(y[test], prediction, score))
            pred_anomalies = prediction[len(test_normaux):]
            for c in ordre_conditions:
                masque = conditions[idx_anomalies] == c
                par_condition[nom][c].append(float(np.mean(pred_anomalies[masque])))

    os.makedirs(arguments.sortie, exist_ok=True)

    # ----- Tableau 1 : comparaison des méthodes -----
    lignes = []
    for nom, liste in par_methode.items():
        t = pd.DataFrame(liste)
        ligne = {"methode": nom}
        for m in ["precision", "rappel", "f1", "taux_faux_positifs", "auc", "exactitude_equilibree"]:
            ligne[m + "_moy"], ligne[m + "_std"] = t[m].mean(), t[m].std(ddof=0)
        lignes.append(ligne)
    comparaison = pd.DataFrame(lignes)
    comparaison.round(3).to_csv(os.path.join(arguments.sortie, "comparaison_methodes.csv"), index=False)

    # ----- Tableau 2 : détection par condition -----
    detection = pd.DataFrame({nom: {c: 100 * np.mean(v) for c, v in conds.items()} for nom, conds in par_condition.items()})
    detection = detection.loc[ordre_conditions]
    detection.round(0).to_csv(os.path.join(arguments.sortie, "detection_par_condition.csv"), index_label="condition")

    print("\n=== Comparaison des méthodes (moyenne sur %d tirages ; AUC : 0,5 = hasard, 1 = parfait) ===" % arguments.tirages)
    resume = comparaison.copy()
    affichage = pd.DataFrame({
        "méthode": resume["methode"],
        "rappel (%)": (100 * resume["rappel_moy"]).round(0),
        "faux positifs (%)": (100 * resume["taux_faux_positifs_moy"]).round(0),
        "exactitude équilibrée (%)": (100 * resume["exactitude_equilibree_moy"]).round(0),
        "précision (%)": (100 * resume["precision_moy"]).round(0),
        "F1": resume["f1_moy"].round(2),
        "AUC": resume["auc_moy"].round(2),
    })
    print(affichage.to_string(index=False))
    part_anomalies = len(idx_anomalies) / (len(idx_anomalies) + len(idx_normaux) * (1 - PART_ENTRAINEMENT))
    print("Lecture : le test contient environ %d %% d'anomalies. La précision et le F1 en sont gonflés ; "
          "appuie-toi sur le rappel, les faux positifs et l'exactitude équilibrée." % round(100 * part_anomalies))
    print("\n=== Part des déploiements défectueux détectés, par condition (%) ===")
    print(detection.round(0).astype(int).to_string())

    # ----- Figure 1 -----
    fig, ax = plt.subplots(figsize=(10, 5.5))
    noms = list(comparaison["methode"])
    x = np.arange(len(noms))
    largeur = 0.27
    for k, (col, titre) in enumerate([("rappel", "Rappel (anomalies détectées)"),
                                      ("taux_faux_positifs", "Faux positifs (normaux alertés)"),
                                      ("exactitude_equilibree", "Exactitude équilibrée")]):
        ax.bar(x + (k - 1) * largeur, 100 * comparaison[col + "_moy"], largeur,
               yerr=100 * comparaison[col + "_std"], capsize=3, label=titre)
    ax.set_xticks(x)
    ax.set_xticklabels(noms, rotation=20, ha="right")
    ax.set_ylabel("%")
    ax.set_ylim(0, 105)
    ax.set_title("Comparaison des méthodes de détection")
    ax.legend(loc="upper center", bbox_to_anchor=(0.5, -0.18), ncol=3)
    fig.tight_layout()
    fig.savefig(os.path.join(arguments.sortie, "comparaison_methodes.png"), dpi=150)
    plt.close(fig)

    # ----- Figure 2 : carte de détection -----
    fig, ax = plt.subplots(figsize=(8.5, 0.45 * len(ordre_conditions) + 2))
    image = ax.imshow(detection.to_numpy(), cmap="RdYlGn", vmin=0, vmax=100, aspect="auto")
    ax.set_xticks(range(len(detection.columns)))
    ax.set_xticklabels(detection.columns, rotation=15)
    ax.set_yticks(range(len(detection.index)))
    ax.set_yticklabels(detection.index)
    for i in range(detection.shape[0]):
        for j in range(detection.shape[1]):
            valeur = detection.iat[i, j]
            ax.text(j, i, "%d" % round(valeur), ha="center", va="center", fontsize=8,
                    color="white" if valeur >= 80 or valeur <= 20 else "black")
    ax.set_title("Déploiements défectueux détectés (%), par condition")
    fig.colorbar(image, ax=ax, label="%")
    fig.tight_layout()
    fig.savefig(os.path.join(arguments.sortie, "detection_par_condition.png"), dpi=150)
    plt.close(fig)

    # ----- Modèle final : meilleur détecteur par F1, entraîné sur tous les normaux -----
    table = comparaison.set_index("methode")
    meilleur = max(MODELES, key=lambda n: table.loc[n, "exactitude_equilibree_moy"])
    imputeur, A, _ = preparer(X.iloc[idx_normaux], X.iloc[idx_normaux])
    scorer = scorer_modele(MODELES[meilleur])
    seuil = seuil_hors_echantillon(scorer, A, X.columns, TAUX_FAUX_POSITIFS_CIBLE)
    moyenne, echelle = normaliser(A, X.columns)
    modele = entrainer(MODELES[meilleur], (A - moyenne) / echelle)
    os.makedirs(os.path.dirname(arguments.modele) or ".", exist_ok=True)
    joblib.dump({"nom": meilleur, "imputeur": imputeur, "moyenne": moyenne, "echelle": echelle, "modele": modele,
                 "seuil": seuil, "variables": list(X.columns)}, arguments.modele)

    print("\nMeilleur détecteur (exactitude équilibrée) : %s -> sauvegardé dans %s" % (meilleur, arguments.modele))
    print("Tableaux et figures dans : %s" % arguments.sortie)
    return 0


def main():
    try:
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    except Exception:
        pass
    analyseur = argparse.ArgumentParser(description="Compare les détecteurs d'anomalies et les méthodes de référence.")
    analyseur.add_argument("--entree", default=os.path.join("donnees", "jeu_de_donnees.csv"))
    analyseur.add_argument("--sortie", default="resultats")
    analyseur.add_argument("--modele", default=os.path.join("modele", "detecteur.joblib"))
    analyseur.add_argument("--tirages", type=int, default=NB_TIRAGES)
    return lancer(analyseur.parse_args())


if __name__ == "__main__":
    sys.exit(main())
