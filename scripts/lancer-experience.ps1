<#
.SYNOPSIS
  Enchaîne des déploiements normaux et anormaux sur Kubernetes et note leurs horaires dans un fichier CSV.

.DESCRIPTION
  Pour chaque essai : (1) l'application tourne normalement pendant la "fenêtre avant",
  (2) on déploie une version (normale ou avec une panne), (3) on observe pendant la "fenêtre après",
  (4) on revient à une version saine. Les mesures sont dans Prometheus ; ce script ne note que les horaires
  et l'étiquette (normal / anomalie). Un script Python lira ensuite Prometheus à ces horaires.

.EXAMPLE
  powershell -ExecutionPolicy Bypass -File scripts\lancer-experience.ps1 -Pilote
  powershell -ExecutionPolicy Bypass -File scripts\lancer-experience.ps1 -Repetitions 5
  powershell -ExecutionPolicy Bypass -File scripts\lancer-experience.ps1 -Scenarios normal,latence -Repetitions 3
#>
param(
    [int]$Repetitions = 1,            # nombre de fois où chaque condition est jouée
    [int]$FenetreAvantSec = 120,      # durée de stabilisation avant chaque déploiement
    [int]$FenetreApresSec = 180,      # durée d'observation après le début du déploiement
    [string[]]$Scenarios = @(),       # filtre : normal, latence, erreurs, fuite_memoire, cpu, bd_inaccessible
    [string]$Sortie = "donnees\deploiements.csv",
    [switch]$Pilote                   # essai court : une condition par type de scénario
)

$ErrorActionPreference = "Continue"

# ---------- Réglages de référence (état sain) ----------
$baseline = @{
    PANNE_LATENCE_MS       = "0"
    PANNE_TAUX_ERREURS     = "0"
    PANNE_FUITE_MEMOIRE_KO = "0"
    PANNE_CPU_MS           = "0"
    HOTE_BD                = "bd"
}

# ---------- Conditions testées ----------
$conditions = @(
    @{ scenario = "normal";          intensite = "0";    pilote = $true;  vars = @{} },
    @{ scenario = "latence";         intensite = "100";  pilote = $false; vars = @{ PANNE_LATENCE_MS = "100" } },
    @{ scenario = "latence";         intensite = "300";  pilote = $true;  vars = @{ PANNE_LATENCE_MS = "300" } },
    @{ scenario = "latence";         intensite = "800";  pilote = $false; vars = @{ PANNE_LATENCE_MS = "800" } },
    @{ scenario = "erreurs";         intensite = "0.03"; pilote = $false; vars = @{ PANNE_TAUX_ERREURS = "0.03" } },
    @{ scenario = "erreurs";         intensite = "0.1";  pilote = $true;  vars = @{ PANNE_TAUX_ERREURS = "0.1" } },
    @{ scenario = "erreurs";         intensite = "0.3";  pilote = $false; vars = @{ PANNE_TAUX_ERREURS = "0.3" } },
    @{ scenario = "fuite_memoire";   intensite = "32";   pilote = $false; vars = @{ PANNE_FUITE_MEMOIRE_KO = "32" } },
    @{ scenario = "fuite_memoire";   intensite = "128";  pilote = $true;  vars = @{ PANNE_FUITE_MEMOIRE_KO = "128" } },
    @{ scenario = "fuite_memoire";   intensite = "512";  pilote = $false; vars = @{ PANNE_FUITE_MEMOIRE_KO = "512" } },
    @{ scenario = "cpu";             intensite = "10";   pilote = $false; vars = @{ PANNE_CPU_MS = "10" } },
    @{ scenario = "cpu";             intensite = "30";   pilote = $true;  vars = @{ PANNE_CPU_MS = "30" } },
    @{ scenario = "cpu";             intensite = "80";   pilote = $false; vars = @{ PANNE_CPU_MS = "80" } },
    @{ scenario = "bd_inaccessible"; intensite = "1";    pilote = $true;  vars = @{ HOTE_BD = "bd-inexistante" } }
)

if ($Pilote) { $conditions = @($conditions | Where-Object { $_.pilote }) }
if ($Scenarios.Count -gt 0) { $conditions = @($conditions | Where-Object { $Scenarios -contains $_.scenario }) }
if ($conditions.Count -eq 0) { Write-Host "Aucune condition ne correspond au filtre demandé." -ForegroundColor Red; exit 1 }

# ---------- Fonctions ----------
function Maintenant {
    (Get-Date).ToUniversalTime().ToString("yyyy-MM-dd'T'HH:mm:ss'Z'", [System.Globalization.CultureInfo]::InvariantCulture)
}

function Deployer($version, $surcharges) {
    $vars = $baseline.Clone()
    foreach ($cle in $surcharges.Keys) { $vars[$cle] = $surcharges[$cle] }
    $vars["VERSION_APP"] = $version
    $arguments = @("-n", "etudiants", "set", "env", "deployment/api")
    foreach ($entree in $vars.GetEnumerator()) { $arguments += ("{0}={1}" -f $entree.Key, $entree.Value) }
    kubectl @arguments | Out-Null
}

function AttendreRollout($delaiSec) {
    kubectl -n etudiants rollout status deployment/api "--timeout=$($delaiSec)s" 2>&1 | Out-Null
    if ($LASTEXITCODE -eq 0) { return "termine" } else { return "delai_depasse" }
}

$cheminCsv = $Sortie
if (-not [System.IO.Path]::IsPathRooted($cheminCsv)) { $cheminCsv = Join-Path (Get-Location).Path $Sortie }
$utf8 = New-Object System.Text.UTF8Encoding($false)

function EcrireLigne($ligne) {
    [System.IO.File]::AppendAllText($cheminCsv, $ligne + "`n", $utf8)
}

# ---------- Vérifications ----------
kubectl -n etudiants get deployment api -o name 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) { Write-Host "Le déploiement 'api' est introuvable. Le cluster est-il démarré ?" -ForegroundColor Red; exit 1 }
kubectl -n etudiants get deployment generateur-charge -o name 2>&1 | Out-Null
if ($LASTEXITCODE -ne 0) { Write-Host "Le générateur de charge est absent : kubectl apply -f k8s/ d'abord." -ForegroundColor Red; exit 1 }

$dossier = Split-Path $cheminCsv -Parent
if ($dossier -and -not (Test-Path $dossier)) { New-Item -ItemType Directory -Path $dossier | Out-Null }
if (-not (Test-Path $cheminCsv)) {
    EcrireLigne "id,scenario,intensite,version,etiquette,debut_deploiement_utc,fin_rollout_utc,fin_observation_utc,rollout,fenetre_avant_s,fenetre_apres_s"
}
$id = [System.IO.File]::ReadAllLines($cheminCsv).Length   # en-tête comprise : donne le prochain numéro

# ---------- Plan d'expérience (ordre aléatoire) ----------
$plan = @()
for ($r = 0; $r -lt $Repetitions; $r++) { $plan += $conditions }
$plan = @($plan | Sort-Object { Get-Random })
$total = $plan.Count
$dureeEstimee = [math]::Round($total * ($FenetreAvantSec + $FenetreApresSec + 120) / 60)
Write-Host ("{0} déploiements prévus, environ {1} minutes. Résultats dans {2}" -f $total, $dureeEstimee, $cheminCsv) -ForegroundColor Cyan
Write-Host "Laisse cette fenêtre ouverte (Ctrl+C pour arrêter : l'application sera remise en état sain)." -ForegroundColor Cyan

# ---------- Déroulement ----------
try {
    Write-Host "Mise en état sain initiale..."
    Deployer "base-0" @{}
    AttendreRollout 240 | Out-Null
    Start-Sleep -Seconds $FenetreAvantSec

    $numero = 0
    foreach ($condition in $plan) {
        $numero++
        $version = "essai-$id"
        $etiquette = "anomalie"
        if ($condition.scenario -eq "normal") { $etiquette = "normal" }
        Write-Host ("[{0}/{1}] {2} (intensité {3}) - version {4}" -f $numero, $total, $condition.scenario, $condition.intensite, $version) -ForegroundColor Yellow

        $debut = Get-Date
        $debutUtc = Maintenant
        Deployer $version $condition.vars
        $delai = [math]::Min($FenetreApresSec, 120)
        $statutRollout = AttendreRollout $delai
        $finRolloutUtc = Maintenant

        $fin = $debut.AddSeconds($FenetreApresSec)
        $reste = ($fin - (Get-Date)).TotalSeconds
        if ($reste -gt 0) { Start-Sleep -Seconds ([int][math]::Ceiling($reste)) }
        $finObservationUtc = Maintenant

        EcrireLigne ("{0},{1},{2},{3},{4},{5},{6},{7},{8},{9},{10}" -f $id, $condition.scenario, $condition.intensite, $version, $etiquette, $debutUtc, $finRolloutUtc, $finObservationUtc, $statutRollout, $FenetreAvantSec, $FenetreApresSec)
        Write-Host ("    rollout : {0}" -f $statutRollout)
        $id++

        Write-Host "    retour à l'état sain..."
        Deployer ("base-{0}" -f $id) @{}
        AttendreRollout 240 | Out-Null
        Start-Sleep -Seconds $FenetreAvantSec
    }
    Write-Host "Terminé. Résultats dans $cheminCsv" -ForegroundColor Green
}
finally {
    Write-Host "Remise en état sain de l'application..." -ForegroundColor Cyan
    Deployer "base-fin" @{}
    AttendreRollout 240 | Out-Null
}
