# QCM-Papier — Guide d'installation et d'utilisation

QCM-Papier est un générateur et correcteur de QCM sur papier. Il s'agit d'un
portage en Python du code HTML+JS de l'Université Lyon 1, avec une interface
GTK 4 et une interface web locale (FastAPI, HTML, CSS et JavaScript).

Le principe : on crée un sujet (plusieurs variantes d'un même QCM), on l'imprime,
les étudiants le remplissent, on scanne les copies, puis le logiciel corrige
automatiquement et exporte les notes vers Scodoc.

### Choisir son interface

- **Navigateur** : Python et l'installation `.[web]` suffisent. Lancez
  `qcm-papier serve` depuis un terminal ; GTK et Rust ne sont pas nécessaires.
- **GTK 4** : installez les dépendances système ci-dessous puis `.[gui]`.
- **Fenêtre Tauri** : utilise l'interface web dans une fenêtre de bureau.
  Cette première version exige encore Python et `.[web]` sur la machine.
  Voir [le guide Tauri](src-tauri/README.md) pour la compilation.

---

## 1. Prérequis

### Python

- **Python 3.10** ou plus récent.

Vérifiez votre version :

```bash
python3 --version
```

### Dépendances système

Ces dépendances concernent l'interface GTK 4. Pour l'interface dans le
navigateur, passez directement à l'installation web ci-dessous.

#### Linux (Fedora / RHEL)

```bash
sudo dnf install gtk4 python3-gobject gtk3-devel
```

#### Linux (Debian / Ubuntu / Mint)

```bash
sudo apt install libgtk-4-dev python3-gi
```

#### macOS (avec Homebrew)

```bash
brew install pygobject3 gtk4
```

#### Windows

L'installation de GTK 4 sur Windows est plus délicate. La méthode recommandée
est d'utiliser [MSYS2](https://www.msys2.org/) :

1. Installez MSYS2 puis ouvrez un terminal **MSYS2 UCRT64**.
2. Installez GTK 4 et les bindings Python :

   ```bash
   pacman -S mingw-w64-ucrt-x86_64-python-gobject mingw-w64-ucrt-x86_64-gtk4
   ```

3. Installez ensuite le paquet `qcm-papier` (voir ci-dessous) depuis ce même
   terminal.

> Si l'interface graphique ne se lance pas, vous pouvez tout de même utiliser
> les commandes en ligne de commande (sans `--edit`).

---

## 2. Installation de qcm-papier

### Interface web locale

Depuis la racine d'une version contenant la commande `serve`, avec
[uv](https://docs.astral.sh/uv/) (installation : `curl -LsSf https://astral.sh/uv/install.sh | sh`,
ou `winget install astral-sh.uv` sous Windows) :

```bash
uv sync --extra web
uv run qcm-papier serve
```

`uv sync` crée l'environnement `.venv` du projet, y installe le bon Python et
les dépendances exactes du fichier `uv.lock` : rien à activer, rien à choisir.

Sans uv, l'environnement se prépare à la main :

```bash
python3 -m venv .venv
source .venv/bin/activate        # Windows PowerShell : .venv\Scripts\Activate.ps1
python -m pip install ".[web]"
python -m qcm_papier serve
```
Le navigateur s'ouvre sur `http://127.0.0.1:8060`. Gardez le terminal ouvert ;
`Ctrl+C` arrête le serveur. Aucune compilation des fichiers HTML/JS n'est nécessaire.

### Installation simple (utilisation)

Récupérez la version publique (branche `main`) :

```bash
git clone https://github.com/Troumad/qcm-papier.git
cd qcm-papier
uv sync --extra gui        # sans uv : pip install ".[gui]"
```

Pour mettre à jour vers la dernière version publiée :

```bash
git pull origin main
uv sync --extra gui        # sans uv : pip install ".[gui]"
```

Les lanceurs (`qcm-papier.command`, `qcm-papier.bat`, `qcm-papier.sh`) utilisent
le `.venv` du projet s'il existe, sinon le `python3` du système.

### Pour développeurs (branche de développement)

La branche `nouvelle_main` contient l'historique de développement. En mode
editable, les mises à jour se font par un simple `git pull` sans
réinstaller le paquet :

```bash
git clone https://github.com/Troumad/qcm-papier.git
cd qcm-papier
git checkout nouvelle_main
uv sync --extra gui
```

`uv sync` installe le projet en mode editable : les mises à jour se font par un
simple `git pull origin nouvelle_main`, suivi de `uv sync --extra gui` si les
dépendances ont changé. Sans uv : `pip install -e ".[gui]"`.

#### Vérifications avant commit

Les outils de vérification (tests, couverture, Ruff, Bandit, pre-commit) s'installent avec :

```bash
uv sync --extra dev        # sans uv : pip install -e ".[dev]"
uv run pre-commit install
```

Chaque `git commit` lance alors les vérifications automatiquement. Pour les
lancer à la main :

```bash
uv run pre-commit run --all-files
uv run pre-commit run gitleaks-history --all-files --hook-stage manual
uv run coverage run -m pytest -q
uv run coverage report
uv run coverage report --omit="qcm_papier/ui/*" --fail-under=80
```

GTK n'est pas nécessaire pour ces vérifications. Pour utiliser aussi
l'interface graphique, installez `.[gui,dev]` avec les prérequis GTK ci-dessus.

Les mêmes vérifications tournent sur GitHub (onglet **Actions**) à chaque push
et à chaque pull request, avec les tests sur Python 3.10 et 3.12.
Les contrôles suivants sont bloquants :

- **Ruff** : erreurs Python, imports inutilisés et tri des imports, pièges courants,
  modernisation et simplifications (`E`, `W`, `F`, `I`, `B`, `UP`, `SIM`).
  `ruff check --fix qcm_papier tests` applique les corrections sûres, dont le tri.
- **ruff-format** : mise en forme ; appliquer `ruff format qcm_papier tests`.
- **Bandit** : analyse de sécurité du code Python de production. Les exceptions
  sont locales et commentées (tirages non cryptographiques, repli de widgets GTK).
- **Gitleaks** : secrets dans les changements indexés avant commit, puis historique
  complet en CI. Les rapports masquent les valeurs détectées. Le premier lancement
  du hook peut télécharger Go et compiler Gitleaks ; aucun binaire système n'est requis.
- **Coverage** : mesure des lignes et branches conditionnelles. Le rapport complet
  inclut GTK ; le seuil de 80 % porte explicitement sur le code hors `ui/`, y compris
  la CLI et le point d'entrée. La couverture Python ne mesure ni JavaScript ni Rust.

Les versions de Ruff, Bandit, Gitleaks et de l'action `setup-uv` sont fixées. Les seules exceptions Ruff
sont documentées dans `pyproject.toml` : longueur des lignes gérée par le formateur,
préférence pour certains blocs explicites, ordre d'initialisation GTK et marqueurs
FastAPI. Il n'est pas nécessaire d'installer Flake8, isort ou Black en plus.

Le [bilan détaillé des tests](docs/TESTS.md) précise les taux par module et les limites.

Les parcours synthétiques de génération, correction, export et reprise ZIP tournent
sans données privées. Les tests utilisant les copies réelles restent complémentaires.
Le test utilisant `math/2026/correction3.pdf` est signalé comme ignoré si
les données locales sont absentes, et exécuté normalement lorsqu'elles sont présentes.

---

## 3. Lancer le programme depuis l'explorateur de fichiers

Pour ouvrir l'interface graphique sans passer par le terminal, des lanceurs
sont fournis à la racine du projet. Un double-clic ouvre l'application vide ;
le projet se charge ensuite depuis le menu **Fichier → Ouvrir**.

### Linux

**Double-clic sur `qcm-papier.desktop`** : selon votre gestionnaire de
fichiers, il peut demander confirmation la première fois (c'est normal, le
fichier n'est pas encore « approuvé »).

Pour l'installer durablement dans le menu des applications :

```bash
cp qcm-papier.desktop ~/.local/share/applications/
chmod +x ~/.local/share/applications/qcm-papier.desktop
```

Il apparaîtra dans le menu des applications sous le nom **QCM-Papier**.

### Windows

Double-cliquez sur **`qcm-papier.bat`** (placé à la racine du projet).
Il utilise `pythonw` pour ne pas ouvrir de fenêtre de terminal.

> Si `pythonw` n'est pas trouvé, remplacez `pythonw` par `python` dans le
> fichier `.bat`.

### macOS

Double-cliquez sur **`qcm-papier.command`** (placé à la racine du projet).
La première fois, le Finder peut bloquer le lancement : faites
**clic droit → Ouvrir** pour autoriser, puis confirmez.

> Les lanceurs partent du principe que Python est accessible sous le nom
> `python3` (Linux/macOS) ou `pythonw` (Windows) et que le paquet
> `qcm-papier` est installé (`pip install -e ".[gui]"`).

---

## 4. Les images d'aide Scodoc

Les captures d'écran affichées dans les dialogues de levée d'anonymat et
d'export des notes se trouvent dans :

```
qcm_papier/data/scodoc/
```

- `Scodoc_student_list.png` — téléchargement de la table des étudiants.
- `Scodoc_eval_get1.png` et `Scodoc_eval_get2.png` — récupération de la feuille
  de notes.
- `Scodoc_eval_send.png` — renvoi des notes dans Scodoc.

Scodoc est régulièrement mis à jour : il suffit de remplacer ces PNG (en
conservant les mêmes noms) puis de relancer l'application.

---

## 5. Utilisation

### En ligne de commande

Le programme s'appelle `qcm-papier` (ou `python3 -m qcm_papier`).

#### Ouvrir un projet dans l'interface graphique

```bash
qcm-papier open -p math/2026/OML1_bis.json --edit
```

`--edit` ouvre la fenêtre graphique. Sans `--edit`, le projet est seulement
validé et un résumé s'affiche.

#### Générer les variantes

Les variantes sont les versions différentes du sujet (ordre des questions/choix
modifié selon l'id de la variante).

```bash
qcm-papier variants -p math/2026/OML1_bis.json
```

Les variantes sont sauvegardées dans le JSON du projet.

#### Générer le PDF du sujet

```bash
qcm-papier pdf -p math/2026/OML1_bis.json -o sujet.pdf
```

Ou tout en un (variantes + PDF) :

```bash
qcm-papier generate -p math/2026/OML1_bis.json -o sujet.pdf
```

Avec `--per-student`, une copie par étudiant est générée (au lieu d'une par
variante).

#### Corriger des copies

```bash
qcm-papier correct -p math/2026/OML1_bis.json --copies math/2026/correction3.pdf --edit
```

Options utiles :

- `--students table.xlsx` — table des étudiants Scodoc (pour la levée d'anonymat).
- `--save etat.json` — sauvegarde l'état de correction (pour recharger plus tard
  sans refaire l'alignement).
- `--load etat.json` — recharge un état de correction sauvegardé.
- `--clair 140` — seuil de détection des cases cochées (augmentez pour des scans
  plus sombres, ex. `--clair 160`).
- `--render dossier/` — produit des images PNG des copies corrigées (overlay
  vert/rouge).
- `--scodoc-input feuille.xlsx` — remplit une feuille Scodoc avec les notes.
- `--output resultats.xlsx` (sans `--scodoc-input`) — classeur Excel des
  résultats : notes, réponses question par question et corrigé (voir
  *Export des résultats*). Une autre extension donne un CSV des notes.

### Interface graphique

L'interface est organisée en onglets :

1. **Fichier** — ouvrir, créer, enregistrer un projet.
2. **Informations** — résumé du projet (exercices, questions, choix, variantes).
3. **Structure** — éditeur des exercices, questions et choix. Chaque ligne de
   l'arborescence porte trois boutons : ▲ et ▼ déplacent l'élément d'un cran,
   ✕ le supprime après confirmation. Un projet garde toujours au moins un
   exercice, et un exercice au moins une question.
4. **Génération** — générer les variantes et le PDF sujet. Dans l'interface
   web, « Aperçu du sujet » affiche le PDF sans quitter l'application :
   navigation page à page (flèches du clavier comprises), zoom de 50 à 300 %,
   et téléchargement depuis la même fenêtre.
5. **Correction** — charger les copies, lancer la correction, voir les pages
   corrigées, lever l'anonymat (Scodoc) et exporter les notes.
6. **Aide** — ce guide.

### Interface web (sans GTK)

Une interface complémentaire existe dans le navigateur : édition, génération,
correction et sauvegarde. Elle utilise Python avec `.[web]`, sans GTK.
L'éditeur de structure applique les mêmes règles que l'interface GTK, y compris
la suppression et le déplacement des exercices et des questions. Dans le
navigateur, les fichiers sont téléchargés dans le dossier habituel ; dans
Tauri, les boîtes de dialogue natives permettent de choisir leur destination.

```bash
uv sync --extra web
uv run qcm-papier serve                              # ouvre le navigateur
uv run qcm-papier serve -p math/2026/OML1_bis.json   # avec un projet ouvert
```

- L'aperçu du sujet est rendu par le serveur avec PyMuPDF, page par page :
  il s'affiche donc dans toutes les fenêtres, y compris celle de
  l'application Tauri sous Linux, où un PDF placé dans un cadre reste blanc.
- Le serveur écoute uniquement sur `127.0.0.1` (port 8060 par défaut,
  `--port` pour le changer) : les copies et les notes restent sur la machine.
- Les fichiers (projet, copies, tables Scodoc) sont choisis dans la page et
  les résultats (projet, PDF, notes, sauvegarde) sont téléchargés.
- La sauvegarde de correction est une archive `.zip` qui contient l'état, les
  copies corrigées en images, **le projet et les fichiers de copies** : on peut la
  recharger plus tard, même sur une autre machine. Elle conserve aussi les copies
  en attente, leur sélection et le seuil de détection.
- Dans le tableau des résultats, un clic affiche la page, un double-clic
  l'ouvre en grand (zoom, n° étudiant, alignement manuel, cases corrigées à la
  souris).

### Questions à réponse libre

- Dans l'onglet **Structure**, le type « Correction manuelle (réponse libre) »
  imprime un cadre dont on règle la largeur et la hauteur (en mm). Deux champs
  facultatifs, **Réponse attendue** et **Éléments de correction** (Markdown),
  servent d'aide au correcteur : ils ne sont jamais imprimés sur le sujet.
- Après la correction automatique, la partie **Questions à réponse libre** de
  l'onglet **Correction** affiche, question par question, le cadre de réponse
  découpé dans chaque copie. Les points se saisissent avec les boutons
  **0**, **½** et le maximum, ou au clavier (Entrée passe à la copie suivante),
  entre 0 et le gain de la question.
- L'aide à la correction s'affiche à côté des réponses et se masque d'une case
  à cocher. **Seulement les réponses à noter** cache les copies déjà notées.
- Tant qu'une réponse libre n'est pas notée, la copie reste **incomplète**. Les
  points saisis sont conservés dans la sauvegarde de correction (`.zip`).
- Dans l'interface GTK, le bouton **Réponses libres…** de l'onglet Correction
  ouvre la même notation dans une fenêtre dédiée.

### Sauvegarde et vérification des copies

- L'en-tête distingue le **projet non enregistré** de la **correction non
  sauvegardée**. Enregistrer le JSON ne sauvegarde pas les résultats de correction.
- Avant de remplacer le projet, une confirmation propose d'enregistrer,
  d'abandonner les changements ou d'annuler. Une correction en cours doit se terminer.
  La fermeture d'un onglet utilise l'avertissement du navigateur.
- Après une modification du sujet, **Générer les variantes** doit être relancé
  avant l'export PDF ou l'aperçu : l'application bloque les variantes périmées.
  Le JSON peut toujours être enregistré comme brouillon ; l'indication de variantes
  périmées est conservée lors de sa réouverture dans l'interface web/Tauri.
- Après un export PDF, un dialogue rappelle que le JSON contient les réponses,
  barèmes et informations nécessaires à la correction, et propose de l'enregistrer.
- **Ctrl/Cmd + S** enregistre le projet. L'export groupé fournit une archive ZIP
  contenant le PDF du sujet et le JSON correspondant.
- Dans le navigateur, le lancement du téléchargement valide la sauvegarde côté
  application : vérifiez le fichier téléchargé, car la page ne peut pas confirmer
  son écriture sur disque.
- Les filtres **À vérifier**, **Étudiant inconnu** et **Incomplètes** facilitent
  la relecture. Un étudiant reste inconnu tant qu'il n'est pas associé à un
  identifiant de la table des étudiants. **Anomalie suivante** parcourt aussi
  les échecs et les numéros étudiant en doublon.
- Avant l'export des notes, un bilan présente les anomalies et demande une
  confirmation si nécessaire. Les catégories peuvent se recouper. Seules les
  lignes correspondant à la table d'export sont renseignées ; en cas de doublon,
  la première note est retenue. Relisez ces copies avant de poursuivre.

### Application de bureau (Tauri)

Le dossier `src-tauri/` fait de l'interface web une application à
double-cliquer : elle lance le serveur Python et ouvre une fenêtre dessus.
Python avec `.[web]` doit encore être installé sur la machine.
**Ouvrir**, **Enregistrer** et **Enregistrer sous** utilisent les boîtes de
dialogue natives. Enregistrer réutilise le chemin choisi ; **Ctrl/Cmd + Maj + S**
permet de le changer. La fermeture propose de sauvegarder le travail en attente.
Voir [le guide Tauri](src-tauri/README.md).

Pour installer les dépendances et lancer Tauri sous Linux ou macOS :

```bash
bash lancer-tauri.sh -p math/2026/OML1_2026.json
```

Si les bibliothèques système manquent sous Debian/Ubuntu ou Fedora, ajouter
`--install-system`. Le script conserve un environnement Python séparé de GTK.

#### Levée d'anonymat (Scodoc)

Après la correction, les copies sont identifiées par un numéro « p******* ».
Pour associer les noms et prénoms :

1. Téléchargez la table des étudiants depuis Scodoc (menu en haut de la page
   principale du semestre).
2. Onglet **Correction** → bouton **Levée d'anonymat Scodoc…**
3. Chargez le fichier Excel obtenu.

**Dans l'interface web**, la même boîte de dialogue permet aussi de charger
les étudiants directement depuis le serveur ScoDoc, sans fichier Excel.

1. Une seule fois, dans l'onglet **Réglages** : adresse du serveur (en
   `https://`), identifiant et mot de passe du **compte ScoDoc dédié** disposant des droits de lecture
   des étudiants et semestres concernés, puis **Tester la connexion**.
2. Dans **Table étudiants (Scodoc)…** : **Se connecter à ScoDoc**, choisir le
   département et le semestre en cours, puis **Charger les étudiants du
   semestre**.

Le mot de passe est rangé dans le trousseau sécurisé du système (Trousseau
macOS, Gestionnaire d'identifiants Windows, Secret Service sous Linux) ; il
n'est jamais écrit dans un fichier ni réaffiché. Sans trousseau disponible,
l'enregistrement est refusé. Selon votre établissement, l'accès au serveur
peut nécessiter le réseau interne ou le VPN. Installez les dépendances avec
`uv sync --extra web`.

Si la connexion échoue avec `[SSL: CERTIFICATE_VERIFY_FAILED] ... unable to get
local issuer certificate`, l'interpréteur utilisé n'a pas de magasin de
certificats : c'est le cas d'un Python installé depuis python.org sous macOS
tant que `/Applications/Python 3.x/Install Certificates.command` n'a pas été
lancé. Passer par `uv sync` puis `uv run` évite le problème.

L'adresse et l'identifiant sont conservés dans `scodoc.json`, dans le dossier
de configuration de l'application ; seul le mot de passe va dans le trousseau.
Un mot de passe laissé vide conserve celui du compte enregistré uniquement si
l'adresse et l'identifiant restent identiques. Un changement de serveur ou de
compte exige de le ressaisir. Après modification des réglages ou expiration du
jeton, reconnectez-vous depuis la fenêtre de sélection des étudiants.

Utilisez l'adresse HTTPS finale du serveur : les redirections sont refusées.
L'intégration lit les départements, semestres en cours et étudiants ; elle
n'envoie aucune note à l'API. L'export des notes reste réalisé par fichier Excel.

En ligne de commande, avec le compte enregistré :

```bash
qcm-papier scodoc status                          # compte enregistré (sans le mot de passe)
qcm-papier scodoc test                            # tester la connexion
qcm-papier scodoc dump -o ~/scodoc_dump -d GEII   # réponses brutes de l'API en JSON
```

Les fichiers de `dump` contiennent des données personnelles : à garder hors
du dépôt Git et à supprimer après usage.

L'identifiant lu sur la copie est `p` + le NIP Scodoc sans son premier chiffre
(ex. NIP `12504873` → `p2504873`).

#### Export des résultats (interface web)

Onglet **Correction** → bouton **Exporter les résultats…**, puis choisissez la
destination :

- **Fichier Excel des résultats** (par défaut), sans fichier ScoDoc :
  - feuille **Notes** : n° étudiant, nom, prénom, note et remarque (copie non
    lue, n° étudiant non trouvé, copie incomplète, doublon) ;
  - feuille **Réponses** : n° étudiant, nom, prénom, variante, une colonne par
    question (Q1, Q2… dans l'ordre du sujet, intitulé en commentaire de
    l'en-tête) et la note. Chaque cellule donne les lettres cochées telles
    qu'imprimées sur la copie : `A`, `AC` pour plusieurs cases, `vide` sans
    réponse, `B → A` quand la seconde chance est utilisée, ou les points d'une
    réponse libre (`à noter` s'ils ne sont pas saisis). Vert : juste ; jaune :
    en partie juste ; rouge : faux ; gris : vide ;
  - feuille **Corrigé** : les bonnes lettres de chaque variante.
- **Feuille de notes ScoDoc** : la feuille téléchargée depuis ScoDoc, remplie
  avec les notes (voir ci-dessous).

L'option « Monter les notes négatives à 0 » vaut pour les deux. Les copies
sont rattachées aux noms après la levée d'anonymat (table ou API ScoDoc).

#### Export des notes Scodoc

Onglet **Correction** → bouton **Exporter les notes Scodoc…** (GTK) ou
**Exporter les résultats…** → **Feuille de notes ScoDoc** (web)

- Choisissez le fichier tableur Scodoc (entrée) et le fichier de sortie.
- Option « Monter les notes négatives à 0 » : les notes négatives sont
  ramenées à 0.

#### Envoi des copies corrigées par mail

Après la levée d'anonymat (l'adresse mail vient de la table étudiants
Scodoc), chaque étudiant peut recevoir sa copie corrigée en PNG, avec en
option le décompte des points par question, le malus et la note sur 20.

- Réglez une fois le compte d'envoi : bouton **Compte mail…** (GTK) ou
  onglet **Réglages** (web) — serveur SMTP, port, identifiant, expéditeur.
  Le port 587 utilise STARTTLS, le port 465 SSL. Le mot de passe n'est
  **jamais enregistré** : il est demandé à chaque envoi, et il n'est jamais
  envoyé sur une connexion non chiffrée.
- Onglet **Correction** → **Envoyer les copies par mail…** : un mail
  individuel par étudiant. La case « Test » envoie les mêmes mails à
  l'expéditeur pour vérifier le rendu. Le bouton ✉ d'une ligne envoie une
  seule copie, éventuellement à une autre adresse.
- Les copies envoyées sont mémorisées dans le projet (coche ✓) : une relance
  ne reprend que les étudiants qui n'ont pas reçu leur copie.
- Si le serveur limite le débit (erreur 4xx), l'envoi réessaie toutes les
  10 s ; **Passer au suivant** abandonne ce destinataire. Une adresse refusée
  (erreur 5xx) n'est pas réessayée. **Annuler l'envoi** s'arrête après le
  mail en cours et affiche le compte-rendu.

Dans l'interface web, la pièce jointe peut être la **copie commentée** en PDF
(voir ci-dessous) au lieu de l'image, et la case « Indiquer la note et les
points » se décoche tant que les notes peuvent encore changer : ni note, ni
points, ni décompte ne partent alors.

#### Copies commentées, statistiques et promo (interface web, application de bureau)

Onglet **Correction** → **Copies commentées et statistiques…** :

- **Copie commentée** d'un étudiant : sa copie scannée (cases en vert ou
  rouge), puis ses réponses question par question avec la bonne réponse. La
  case « Afficher la copie commentée » la montre sous la copie affichée.
- **Corrigé expliqué** (facultatif) : un PDF où chaque question tient dans un
  cadre (énoncé, bonne réponse, explication), accompagné de la position de
  ces cadres. Chaque question ratée est alors reprise telle qu'elle est mise
  en page dans le corrigé, et les cases cochées par l'étudiant y sont
  entourées (vert : juste, rouge : faux). L'application « QCM Python »
  produit ce fichier avec chaque tirage (`*_corrige_etudiants.pdf`) ; le
  format est décrit en tête de `qcm_papier/feedback.py`. Un corrigé dont les
  bonnes réponses ne sont pas celles du projet est refusé. Il est conservé
  dans la sauvegarde de la correction.
- **Copies commentées de la promo** : toutes les copies dans un seul PDF,
  triées par nom, un signet par étudiant ; au choix les seules erreurs ou
  toutes les questions, avec ou sans les notes.
- **Statistiques des réponses** (document enseignant) : notes (moyenne,
  médiane, répartition), puis pour chaque question la part de réponses
  justes, en partie justes, fausses et vides et la part de chaque
  proposition ; avec un corrigé expliqué, le détail question par question.

Ces documents sont aussi dans **Exporter les résultats…**, avec le **dossier
complet en PDF** : pour chaque sujet, les statistiques des réponses, le sujet
corrigé (le corrigé expliqué en entier), puis la copie commentée de chaque
étudiant, avec des signets.

**N° étudiant saisi à la main.** Dans la visionneuse, le numéro s'écrit
`p1234567`, `1234567` ou comme le NIP à 8 chiffres : il est ramené à la forme
de la table étudiants. S'il n'y figure pas, un message le dit : la copie
reste « non identifiée » dans le récapitulatif d'export.

**Devoirs.** Un devoir est le dossier d'un sujet : son projet (`.json` avec
variantes), son corrigé expliqué et un sous-dossier `scans/` avec les copies.
Onglet **Fichier** :

- **Ouvrir un devoir…** remplace le projet ouvert : le projet, les copies et
  le corrigé expliqué sont chargés d'un coup. Le dossier peut contenir
  plusieurs devoirs (toute une série de QCM Python).
- **Ajouter un devoir…** ajoute un sujet à ceux déjà chargés (bouton aussi
  présent dans l'onglet Correction).

**Promo : plusieurs sujets.** Tous les sujets chargés se corrigent ensemble
dans l'onglet **Correction**, avec ses outils habituels (visionneuse,
alignement manuel, cases à la souris, n° étudiant, levée d'anonymat, mails).
« Lancer la correction » rend chaque copie au sujet dont elle porte le
code-barres : inutile de dire quel scan va avec quel projet. Une colonne
**Sujet** apparaît dans le tableau. Corriger de nouveau ne touche que les
fichiers cochés : un devoir ajouté après coup ne refait pas les autres.
Avec plusieurs sujets :

- les copies commentées de tous les étudiants tiennent dans un seul PDF, et
  les statistiques des réponses sont données sujet par sujet ;
- **Exporter les résultats** écrit la feuille **Notes** (tous les étudiants,
  avec leur sujet) et **un onglet par sujet** pour les réponses, puisque les
  questions diffèrent d'un sujet à l'autre ;
- chaque étudiant reçoit par mail la copie commentée de son sujet ;
- **Sauvegarder** emporte tous les sujets et leurs corrigés expliqués.

**Statistiques de la promo.** Avec plusieurs sujets, les statistiques (et le
dossier complet) commencent par un tableau de **toutes les questions posées
à la promo, rangées par numéro de banque**. Une question posée dans plusieurs
sujets n'y figure qu'une fois, avec son numéro dans chaque sujet, le total
des réponses justes et le détail par sujet :
`E01-004  S2-Q2 ; S3-Q2  7 / 14  S2 : 5/11  S3 : 2/3`. Le numéro de banque
vient du corrigé expliqué (champ `banque`) ; les questions d'un sujet sans
corrigé expliqué restent seules, en fin de tableau.

Avec plusieurs sujets, les onglets Informations, En-tête et pied de page,
Structure et Génération reçoivent **un sous-onglet par sujet** : on y choisit
le sujet affiché, sans toucher à la correction. « Enregistrer » enregistre le
sujet affiché. Les questions à réponse libre se notent sujet par sujet (la
liste des questions porte le nom du sujet).

Deux sujets peuvent porter les **mêmes numéros de variante** : chaque fichier
de copies retient le devoir avec lequel il est arrivé (son dossier `scans/`)
et ce sujet est essayé d'abord. Pour une copie chargée à part, ou rangée dans
le mauvais devoir, la visionneuse accepte « sujet:variante » dans le champ
Variante (par exemple `2:3416` pour le sujet n° 2).

#### Alignement manuel des repères

Si une copie est mal scannée et que les 5 repères d'orientation ne sont pas
trouvés automatiquement, le logiciel demande de les placer à la main :

1. Cliquez sur les 5 repères dans l'ordre : à gauche de haut en bas, puis à
   droite de bas en haut.
2. Les repères déjà détectés sont marqués en bleu clair sur toutes les copies.
3. Une fois les 5 points placés, la correction se fait par transformation
   affine de la page.

> Pour un alignement manuel fiable, évitez de zoomer : restez à 100 % et
> utilisez la fenêtre à sa taille initiale. Le défilement (scroll) n'affecte
> pas le placement.

#### Cases corrigées à la souris (interface web)

Quand la lecture automatique se trompe (coche trop légère, case gommée ou
raturée, trait qui déborde), le correcteur indique lui-même la réponse :

1. Double-cliquez la page dans le tableau des résultats, puis cliquez
   **Corriger les cases à la souris**.
2. Cliquez une case : elle passe de non cochée à cochée, ou l'inverse. La note
   est recalculée aussitôt ; un second clic rend la case à la détection.
3. Sur la copie corrigée, une **croix violette** marque une coche ajoutée par le
   correcteur et un **cercle violet barré** une coche retirée. Ces marques
   figurent aussi sur les copies envoyées aux étudiants.
4. **Rétablir la détection automatique** annule toutes les corrections de la
   page.

Le choix du correcteur est conservé dans la sauvegarde de correction et quand
les cases sont relues avec un autre seuil de détection. Il est perdu si la page
est corrigée de nouveau (autre variante, alignement manuel, nouvelle
correction des copies) : faites ces étapes d'abord.

---

## 6. Dépannage

### « Interface graphique indisponible »

GTK 4 n'est pas installé. Revenez à la section *Dépendances système*.
En attendant, les commandes en ligne de commande fonctionnent sans `--edit`.

### Les captures d'écran Scodoc ne s'affichent pas

Vérifiez que les fichiers sont bien présents dans `qcm_papier/data/scodoc/`.
En cas d'erreur, un message s'affiche dans le terminal :
`[scodoc-image] image absente : …` ou `[scodoc-image] échec chargement …`.

### Une copie mal scannée n'est pas corrigée

Utilisez l'alignement manuel (clic sur les 5 repères). Si le problème persiste,
augmentez le seuil `--clair` (ex. `--clair 160`).

---

## 7. Licence

GPL-3.0-or-later. Portage Python/GTK 4 du code HTML+JS de l'Université Lyon 1.
