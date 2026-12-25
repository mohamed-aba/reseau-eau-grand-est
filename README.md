# Des rues aux pressions : réseau d'eau potable hypothétique dans le Grand Est

Afin d'étudier la pression de l'eau dans un quartier sans avoir le plan du réseau, ce script trace un réseau hypothétique sur les rues, puis calcule les pressions avec EPANET. Il marche pour une commune du Grand Est ou pour un de ses quartiers, avec des données publiques.

**[Voir la page du projet, avec les trois cartes et la vidéo de démonstration](https://mohamed-aba.github.io/reseau-eau-grand-est/)**

> **Le réseau est hypothétique, sans lien avec le réseau réel.** Le modèle n'est pas calé et il ne sert pas à faire un diagnostic.

![Extrait de Colmar : pression au poteau incendie et diamètres](exemple_colmar/carte_colmar.png)

*Extrait de Colmar. Un point est un nœud, avec la pression quand un poteau incendie y est ouvert : orange de 10 à 20 m, jaune de 20 à 30 m, bleu au-dessus de 30 m. Un trait est une conduite, plus épaisse quand le diamètre est grand. Un carré bleu foncé est l'entrée d'eau d'un quartier. Un contour rouge montre un quartier avec une alerte.*

## Ce que fait le script

1. Il télécharge les rues, les bâtiments et les quartiers (IRIS) sur les services de l'IGN.
2. Il transforme les rues en réseau : un carrefour devient un nœud et une rue devient une conduite.
3. Il demande l'altitude de chaque nœud à l'IGN.
4. Il répartit la consommation selon les logements, et les fuites selon la longueur des conduites.
5. Il ouvre un poteau incendie à chaque nœud, l'un après l'autre, à l'heure de pointe. Si la pression est sous 10 m, il augmente le diamètre des conduites qui perdent le plus de charge.
6. Il écrit un tableau, une carte QGIS déjà mise en couleur et un fichier EPANET par quartier.

## Lancer le script

Il faut Python 3.10 à 3.13 et une connexion internet.

```
pip install -r requirements.txt
python quartiers_grand_est.py
```

Avec [uv](https://docs.astral.sh/uv/), sans rien installer :

```
uv run --python 3.13 --with wntr --with six --with geopandas quartiers_grand_est.py
```

Le script demande le département, la commune, puis le quartier. Exemple pour tout Colmar : `9`, `colmar`, `0`.

| Fichier dans `resultats/` | Contenu |
|---|---|
| `bilan_quartiers.csv` | une ligne par quartier : longueur, logements, dénivelé, pressions, alerte |
| `resultats.gpkg` | 4 couches pour QGIS : `bilan`, `conduites`, `noeuds`, `baches` |
| un `.inp` par quartier | le modèle à ouvrir dans EPANET |

## Exemple : les 26 quartiers de Colmar

Le dossier [`exemple_colmar`](exemple_colmar) contient le tableau complet et le modèle EPANET de Centre Centre.

| Quartier | Conduites (km) | Logements | Pression au poteau le plus faible (m) | Alerte |
|---|---|---|---|---|
| Centre Centre | 6,91 | 1 451 | 19,0 | rien |
| Centre Nord-Ouest | 8,54 | 1 353 | 19,8 | rien |
| Saint-Léon Nord | 9,42 | 867 | 10,1 | 17 % des rues non reliées |
| Maraîchers | 53,62 | 3 243 | 10,2 | trop grand pour une seule entrée |

22 quartiers sur 26 n'ont pas d'alerte. Une pression juste au-dessus de 10 m est normale, car le script augmente les diamètres jusqu'à cette limite.

## Comparaison avec un modèle fait à la main

Le quartier Brichambeau, à Vandœuvre-lès-Nancy, a d'abord été modélisé à la main avec QGIS et QGISRed.

| Brichambeau | À la main | Script, même entrée d'eau | Script, entrée choisie seul |
|---|---|---|---|
| Longueur (km) | 4,585 | 5,66 | 5,66 |
| Nœuds | 84 | 115 | 115 |
| Pression la plus basse à 7 h (m) | 29,9 | 30,0 | 30,0 |
| Poteau le plus faible (m) | 20,3 | 20,1 | 16,2 |

Avec la même entrée d'eau, les pressions sont presque les mêmes. Mais la position de l'entrée change le résultat au poteau de 4 m, donc il faut la vérifier pour chaque quartier. Les deux modèles sont hypothétiques : cette comparaison contrôle le script, pas la réalité. Le contour utilisé est celui du quartier de la mairie, pas un IRIS.

## Hypothèses

| Donnée | Valeur |
|---|---|
| Consommation dans le Grand Nancy | volumes 2024 de chaque commune |
| Consommation ailleurs | 143 L/j par habitant, moyenne France |
| Fuites | 6,27 m³/km/j dans le Grand Nancy, 3,2 ailleurs (moyenne France) |
| Rugosité | Hazen-Williams, C = 130 |
| Charge à l'entrée | nœud le plus haut + 30 m |
| Diamètres | 150 mm dans une boucle, 100 mm en antenne, jusqu'à 250 mm si besoin |
| Poteau incendie | 60 m³/h, avec 10 m de pression au minimum |

## Limites

- Le tracé, les diamètres et l'entrée d'eau sont supposés.
- Il n'y a pas de mesures sur le terrain, donc pas de calage.
- Un seul poteau est ouvert à la fois.
- Au-delà de 40 m de dénivelé ou de 100 ha, une seule entrée d'eau n'est plus réaliste. Le script affiche une alerte.
- Le script met une conduite dans presque toutes les rues, donc il en trace sans doute trop.

## Sources

- IGN : BD TOPO (rues, bâtiments), RGE ALTI (altitudes), IRIS GE (quartiers, avec l'INSEE).
- INSEE : habitants et logements en 2023.
- Consommation et fuites : [rapport SISPEA 2024](https://www.eaufrance.fr/sites/default/files/documents/rapport_sispea_2024_vf.pdf), [indicateur P106.3](https://www.services.eaufrance.fr/indicateurs/P106.3) et [rapport 2024 du Grand Nancy](https://www.esseylesnancy.fr/sites/default/files/media/downloads/delib_12_pj_1-_rapport_2024_eau_et_assainissement_1.pdf).
- Calcul : [EPANET](https://www.epa.gov/water-research/epanet) avec [WNTR](https://github.com/USEPA/WNTR).
