"""Des rues aux pressions, pour les communes du Grand Est et leurs quartiers.

Le script demande le département, la commune, puis le quartier :
python -m uv run --python 3.13 --with wntr --with six --with geopandas quartiers_grand_est.py

Réseau hypothétique, tracé sur les rues, sans lien avec le réseau réel.
"""
import json
import re
import sqlite3
import sys
import time
import unicodedata
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path

import geopandas as gpd
import networkx as nx
import numpy as np
import pandas as pd
import shapely
import wntr
from pyproj import Transformer
from shapely.geometry import LineString, Point
from shapely.ops import substring
from wntr.epanet.toolkit import ENepanet
from wntr.epanet.util import EN

# ---------------------------------------------------------------- les 10 départements du Grand Est
# habitants et logements en 2023 (INSEE) : ils donnent le nombre d'habitants par logement
DEPARTEMENTS = {
    "Ardennes": ("08", 265893, 144759),
    "Aube": ("10", 310447, 169440),
    "Marne": ("51", 563076, 304459),
    "Haute-Marne": ("52", 168331, 100360),
    "Meurthe-et-Moselle": ("54", 732236, 389086),
    "Meuse": ("55", 180290, 100335),
    "Moselle": ("57", 1051309, 539299),
    "Bas-Rhin": ("67", 1163810, 593877),
    "Haut-Rhin": ("68", 770738, 396502),
    "Vosges": ("88", 357248, 216751),
}
CONSO_HAB = 143                     # L par habitant et par jour, moyenne France 2024 (SISPEA)
FUITES_FRANCE = 3.2                 # m3 par km et par jour, moyenne France (SISPEA)

# ---------------------------------------------------------------- les 20 villes du Grand Nancy, chiffres locaux
# code INSEE, m3 consommés en 2024 (rapport eau du Grand Nancy, p. 19), logements en 2023 (INSEE)
VILLES = {
    "Nancy": ("54395", 5424181, 73117),
    "Vandœuvre-lès-Nancy": ("54547", 1643611, 17216),
    "Art-sur-Meurthe": ("54025", 75120, 710),
    "Dommartemont": ("54165", 30930, 281),
    "Essey-lès-Nancy": ("54184", 465367, 4700),
    "Fléville-devant-Nancy": ("54197", 121995, 1030),
    "Heillecourt": ("54257", 269161, 2619),
    "Houdemont": ("54265", 159870, 968),
    "Jarville-la-Malgrange": ("54274", 405374, 5229),
    "Laneuveville-devant-Nancy": ("54300", 316912, 3038),
    "Laxou": ("54304", 737747, 7865),
    "Ludres": ("54328", 441963, 2713),
    "Malzéville": ("54339", 435044, 3995),
    "Maxéville": ("54357", 615832, 4706),
    "Pulnoy": ("54439", 243018, 2344),
    "Saint-Max": ("54482", 406930, 5716),
    "Saulxures-lès-Nancy": ("54495", 183978, 1997),
    "Seichamps": ("54498", 223426, 2315),
    "Tomblaine": ("54526", 441742, 4131),
    "Villers-lès-Nancy": ("54578", 666631, 8367),
}

# ---------------------------------------------------------------- hypothèses (les mêmes que pour Brichambeau)
FUITES_NANCY = 6.27                 # m3 par km et par jour, moyenne 2024 du Grand Nancy
C_HW = 130                          # rugosité Hazen-Williams
P_ENTREE = 30                       # charge à l'entrée = noeud le plus haut + 30 m
DN_BOUCLE, DN_ANTENNE = 150, 100    # mm
DN_POSSIBLES = [100, 150, 200, 250]
Q_POTEAU = 60                       # m3/h au poteau ouvert
P_POTEAU = 10                       # m demandés au poteau ouvert
NB_ENTREES = 3                      # on compare 1, 2 et 3 entrées d'eau
DENIVELE_MAX = 40                   # m, au-delà le bas du quartier dépasse 70 m de pression
SURFACE_MAX = 100                   # ha, au-delà une seule entrée n'a plus de sens
PROFIL = [0.43, 0.35, 0.35, 0.35, 0.43, 0.69, 1.38, 2.14, 1.76, 1.23, 1.0, 1.0,
          1.23, 1.08, 0.85, 0.77, 0.85, 1.08, 1.46, 1.76, 1.46, 1.11, 0.73, 0.5]

# ---------------------------------------------------------------- règles de tracé
NATURES = ["Route à 1 chaussée", "Route à 2 chaussées", "Rond-point"]
PART_DEDANS = 0.5                   # une rue est gardée si la moitié est dans le quartier
RACCORD_MAX = 500                   # m de rues voisines pour rattacher un îlot de rues
AUTOUR_MAISONS = 100                # m gardés autour des logements, si la zone dépasse SURFACE_MAX
HAMEAU_MIN = 10                     # logements, un groupe de maisons plus petit est laissé de côté

WFS = "https://data.geopf.fr/wfs/ows"
ALTI = "https://data.geopf.fr/altimetrie/1.0/calcul/alti/rest/elevation.json"
CACHE = Path("donnees_ign")
SORTIE = Path("resultats")


# ================================================================ 1. données IGN
def lire_json(url, params):
    """Une requête à l'IGN, trois essais."""
    adresse = url + "?" + urllib.parse.urlencode(params, safe=":,/")
    for essai in range(3):
        try:
            with urllib.request.urlopen(adresse, timeout=120) as r:
                return json.load(r)
        except urllib.error.HTTPError as e:
            erreur = f"{e} {e.read()[:300].decode(errors='replace')}"
        except (OSError, json.JSONDecodeError) as e:
            erreur = e
        time.sleep(3)
    sys.exit(f"L'IGN ne répond pas ({erreur}).\nAdresse demandée : {adresse[:300]}")


def couche_ign(nom, fichier, filtre):
    """Une couche de l'IGN, téléchargée une seule fois. filtre = {"BBOX": ...} ou {"CQL_FILTER": ...}"""
    if fichier.exists():
        return gpd.read_file(fichier)
    objets, pas = [], 5000
    while True:
        page = lire_json(WFS, {
            "SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetFeature",
            "TYPENAMES": nom, "SRSNAME": "EPSG:2154", **filtre,
            "OUTPUTFORMAT": "application/json", "SORTBY": "cleabs",
            "COUNT": pas, "STARTINDEX": len(objets)})["features"]
        objets += page
        print(f"  {nom.split(':')[1]} : {len(objets)} objets reçus")
        if len(page) < pas:
            break
    if not objets:
        sys.exit(f"Aucun objet reçu pour {nom}.")
    couche = gpd.GeoDataFrame.from_features(objets, crs="EPSG:2154")
    couche["geometry"] = shapely.force_2d(couche.geometry.values)
    fichier.parent.mkdir(parents=True, exist_ok=True)
    couche.to_file(fichier, driver="GPKG")
    return couche


def communes(departement):
    """Code INSEE et nom de toutes les communes d'un département, d'après la couche IRIS de l'IGN."""
    code = DEPARTEMENTS[departement][0]
    fichier = CACHE / f"communes_{code}.csv"
    if fichier.exists():
        return pd.read_csv(fichier, dtype=str)
    lignes, pas = [], 5000
    while True:
        page = lire_json(WFS, {
            "SERVICE": "WFS", "VERSION": "2.0.0", "REQUEST": "GetFeature",
            "TYPENAMES": "STATISTICALUNITS.IRISGE:iris_ge", "CQL_FILTER": f"code_insee LIKE '{code}%'",
            "PROPERTYNAME": "cleabs,code_insee,nom_commune", "OUTPUTFORMAT": "application/json",
            "SORTBY": "cleabs", "COUNT": pas, "STARTINDEX": len(lignes)})["features"]
        lignes += [(o["properties"]["code_insee"], o["properties"]["nom_commune"]) for o in page]
        if len(page) < pas:
            break
    if not lignes:
        sys.exit(f"Aucune commune reçue pour le département {code}.")
    t = pd.DataFrame(lignes, columns=["CODE", "NOM"]).drop_duplicates("CODE").sort_values("NOM")
    double = t.NOM.duplicated(keep=False)           # deux communes du même nom : on ajoute le code
    t["NOM"] = t.NOM.where(~double, t.NOM + " " + t.CODE)
    t.to_csv(fichier, index=False)
    return t


def quartiers_ville(code, dossier):
    """Quartiers d'une ville : les IRIS de l'INSEE. Un village a un seul IRIS, la commune entière."""
    q = couche_ign("STATISTICALUNITS.IRISGE:iris_ge", dossier / "iris.gpkg",
                   {"CQL_FILTER": f"code_insee='{code}'"})
    double = q.nom_iris.duplicated(keep=False)      # deux IRIS du même nom : on ajoute le code
    q["QUARTIER"] = q.nom_iris.where(~double, q.nom_iris + " " + q.code_iris.astype(str).str[-4:])
    return q[["QUARTIER", "geometry"]]


def zone_batie(commune, batiments):
    """Une zone de plus de 100 ha contient souvent des champs et des forêts : on garde les abords des logements."""
    b = batiments[batiments.centroid.within(commune) & (batiments.nombre_de_logements > 0)]
    if b.empty:
        return commune
    maisons = b.centroid
    zone = maisons.buffer(AUTOUR_MAISONS).union_all().buffer(50).buffer(-50).intersection(commune)
    blocs = [z for z in shapely.get_parts(zone)
             if b.nombre_de_logements[maisons.within(z)].sum() >= HAMEAU_MIN]
    return shapely.union_all(blocs) if blocs else zone


def altitudes(points):
    """Altitude du sol (m) pour une liste de (x, y), par le service RGE ALTI de l'IGN."""
    fichier = CACHE / "altitudes.csv"
    connues = {}
    if fichier.exists():
        t = pd.read_csv(fichier)
        connues = {(x, y): z for x, y, z in zip(t.X, t.Y, t.Z)}
    cles = [(round(x, 1), round(y, 1)) for x, y in points]
    manque = sorted(set(cles) - set(connues))
    vers_gps = Transformer.from_crs(2154, 4326, always_xy=True)
    for i in range(0, len(manque), 50):
        lot = manque[i:i + 50]
        lon, lat = vers_gps.transform([p[0] for p in lot], [p[1] for p in lot])
        rep = lire_json(ALTI, {
            "lon": "|".join(f"{v:.7f}" for v in lon), "lat": "|".join(f"{v:.7f}" for v in lat),
            "resource": "ign_rge_alti_wld", "delimiter": "|", "zonly": "true"})["elevations"]
        z = [e["z"] if isinstance(e, dict) else e for e in rep]
        if len(z) != len(lot) or min(z) < -100:
            sys.exit(f"Altitudes incomplètes : {len(z)} reçues pour {len(lot)} points, minimum {min(z)}.")
        connues.update(zip(lot, z))
        time.sleep(0.3)                     # le service accepte 5 requêtes par seconde
    if manque:
        pd.DataFrame([(x, y, z) for (x, y), z in connues.items()],
                     columns=["X", "Y", "Z"]).to_csv(fichier, index=False)
    return [connues[c] for c in cles]


# ================================================================ 2. des rues au réseau
def cle(point):
    return (round(point[0], 1), round(point[1], 1))


def ajouter(g, geom, importance, pont=0):
    """Ajoute une rue au graphe ; entre deux noeuds, la plus courte des deux rues reste."""
    a, b = cle(geom.coords[0]), cle(geom.coords[-1])
    if a == b or (g.has_edge(a, b) and g[a][b]["long"] <= geom.length):
        return
    g.add_edge(a, b, geom=geom, long=geom.length, imp=importance, pont=pont)


def doublons(rues):
    """Seconde chaussée des avenues à 2 chaussées : une conduite suffit pour les deux."""
    deux = rues[rues.nature == "Route à 2 chaussées"]
    deux = deux.loc[deux.length.sort_values(ascending=False).index]
    gardees, a_retirer = [], []
    for i, g in deux.geometry.items():
        en_face = 0
        for t in np.linspace(0.05, 0.95, 10):
            p = g.interpolate(t, normalized=True)
            s, d = shapely.line_locate_point(gardees, p), shapely.distance(gardees, p)
            # à côté, pas dans la suite
            en_face += bool(((s > 1) & (s < shapely.length(gardees) - 1) & (d > 2) & (d < 30)).any())
        if en_face >= 7:
            a_retirer.append(i)
        else:
            gardees.append(g)
    return a_retirer


def graphe_rues(rues):
    """Graphe de toute la commune : noeuds = carrefours, arêtes = rues, ponts compris."""
    rues = rues[rues.nature.isin(NATURES) & ~rues.fictif.astype(str).str.lower().isin(["true", "1"])
                & (rues.etat_de_l_objet == "En service")]
    if rues.empty:
        sys.exit("Aucune rue gardée : les champs de la BD TOPO ont peut-être changé.")
    rues = rues.explode(index_parts=False).reset_index(drop=True)

    # chaque rond-point devient un seul noeud, en son centre
    ronds = rues[rues.nature == "Rond-point"].geometry
    zones = list(shapely.get_parts(ronds.buffer(0.5).union_all())) if len(ronds) else []
    centres = [Point(*cle(z.envelope.centroid.coords[0])) for z in zones]
    arbre = shapely.STRtree(zones) if zones else None

    def au_centre(p):
        if arbre is not None:
            for k in arbre.query(Point(p), predicate="intersects"):
                return centres[k].coords[0]
        return p

    rues = rues[rues.nature != "Rond-point"]
    en_trop = doublons(rues)
    seconde = rues.loc[en_trop]
    rues = rues.drop(index=en_trop)

    g = nx.Graph()
    ponts = (rues.position_par_rapport_au_sol.astype(str) != "0").astype(int)
    for geom, imp, pont in zip(rues.geometry, rues.importance.astype(int), ponts):
        c = [p[:2] for p in geom.coords]
        c[0], c[-1] = au_centre(c[0]), au_centre(c[-1])
        c[0], c[-1] = cle(c[0]), cle(c[-1])
        ajouter(g, LineString(c), imp, pont)

    # une rue qui arrivait sur la chaussée retirée est prolongée jusqu'à la chaussée gardée
    bouts = {cle(au_centre(p[:2])) for s in seconde.geometry for p in (s.coords[0], s.coords[-1])}
    aretes = None
    for n in sorted(bouts & set(g)):
        if aretes is None:                  # liste refaite seulement quand le graphe a changé
            aretes = list(g.edges(data="geom"))
            formes = np.array([geom for _, _, geom in aretes], dtype=object)
        pres = np.flatnonzero(shapely.dwithin(formes, Point(n), 30))
        voisines = [aretes[k][:2] for k in pres if n not in aretes[k][:2]]
        if not voisines:
            continue
        a, b = min(voisines, key=lambda e: g.edges[e]["geom"].distance(Point(n)))
        if nx.has_path(g, n, a) and nx.shortest_path_length(g, n, a, weight="long") < 60:
            continue                        # déjà relié tout près
        aretes = None
        d = dict(g.edges[a, b])
        s = d["geom"].project(Point(n))
        pied = cle(d["geom"].interpolate(s).coords[0])
        if pied not in (a, b):
            g.remove_edge(a, b)
            for bout in (substring(d["geom"], 0, s), substring(d["geom"], s, d["geom"].length)):
                c = list(bout.coords)
                c = [pied if cle(p) == pied else p for p in c]
                ajouter(g, LineString(c), d["imp"], d["pont"])
        if pied != n:
            ajouter(g, LineString([n, pied]), d["imp"])
    return g


def reseau_quartier(g, polygone):
    """Rues du quartier, en un seul bloc. Rend le réseau et la part des rues raccordée."""
    dedans = [(a, b) for a, b, d in g.edges(data=True)
              if d["geom"].intersection(polygone).length >= PART_DEDANS * d["long"]]
    net = g.edge_subgraph(dedans).copy()
    nx.set_edge_attributes(net, 0, "hors")
    if not dedans:
        return net, 0
    total = net.size("long")
    blocs = sorted(nx.connected_components(net), key=lambda c: -net.subgraph(c).size("long"))
    principal, reste = set(blocs[0]), [set(b) for b in blocs[1:]]
    chemins = []
    while reste:                            # rattache l'îlot le plus proche, puis recommence
        dist, voies = nx.multi_source_dijkstra(g, principal, weight="long", cutoff=RACCORD_MAX)
        proches = [(dist[n], n, i) for i, b in enumerate(reste) for n in b if n in dist]
        if not proches:
            break
        _, n, i = min(proches)
        chemins.append(voies[n])
        principal |= reste.pop(i) | set(voies[n])
    for voie in chemins:
        for a, b in zip(voie, voie[1:]):
            if not net.has_edge(a, b):
                net.add_edge(a, b, **g[a][b], hors=1)
    net = net.subgraph(principal).copy()
    relie = sum(d["long"] for _, _, d in net.edges(data=True) if not d["hors"]) / total
    return net, relie


def choisir_entrees(net, g):
    """Entrées d'eau possibles, en bordure du quartier, de la plus logique à la moins logique."""
    bord = {}
    for n in net:
        dehors = [g[n][v]["imp"] for v in g[n] if not net.has_edge(n, v)]
        if dehors:
            bord[n] = min(dehors)           # importance IGN : 1 = grande route, 6 = desserte
    if not bord:
        bord = {n: 0 for n in net}
    # plus grande rue extérieure, puis la plus centrale
    meilleurs = sorted(n for n in bord if bord[n] == min(bord.values()))
    loin = {n: max(nx.single_source_dijkstra_path_length(net, n, weight="long").values())
            for n in meilleurs}
    premiere = min(meilleurs, key=loin.get)
    entrees = [premiere]
    while len(entrees) < NB_ENTREES:        # les suivantes : en bordure, le plus loin des premières
        dist = nx.multi_source_dijkstra_path_length(net, set(entrees), weight="long")
        suivante = max(sorted(bord), key=dist.get)
        if dist[suivante] < 100:
            break
        entrees.append(suivante)
    return entrees


def logements_par_noeud(batiments, polygone, noeuds):
    """Les logements de chaque bâtiment du quartier vont au noeud le plus proche."""
    b = batiments[batiments.centroid.within(polygone) & (batiments.nombre_de_logements > 0)]
    total = dict.fromkeys(noeuds, 0)
    if len(b):
        arbre = shapely.STRtree([Point(n) for n in noeuds])
        for k, nb in zip(arbre.nearest(b.centroid.values), b.nombre_de_logements):
            total[noeuds[k]] += int(nb)
    return total


# ================================================================ 3. modèle EPANET
def modele(net, ids, alti, entrees, dn, demande):
    """Modèle WNTR du quartier. demande = débit moyen de chaque noeud, en m3/s."""
    wn = wntr.network.WaterNetworkModel()
    wn.options.hydraulic.inpfile_units = "LPM"
    wn.options.hydraulic.headloss = "H-W"
    wn.options.time.duration = 24 * 3600
    wn.add_pattern("Jour", PROFIL)
    for n, i in ids.items():
        wn.add_junction(i, demande[n], "Jour", alti[n], n)
    for k, (x, y) in enumerate(entrees, 1):
        wn.add_reservoir(f"BACHE{k}", max(alti.values()) + P_ENTREE, coordinates=(x - 10, y))
        wn.add_pipe(f"ENTREE{k}", f"BACHE{k}", ids[x, y], 10, max(dn.values()) / 1000, C_HW)
    for k, (a, b, d) in enumerate(net.edges(data=True), 1):
        wn.add_pipe(f"P{k}", ids[a], ids[b], d["long"], dn[f"P{k}"] / 1000, C_HW)
        points = list(d["geom"].coords)
        if cle(points[0]) != a:
            points.reverse()
        wn.get_link(f"P{k}").vertices = points[1:-1]
    return wn


class Calcul:
    """Calcul à l'heure de pointe avec EPANET, assez rapide pour ouvrir un poteau à chaque noeud."""

    def __init__(self, wn, dossier):
        pointe = max(PROFIL)
        inp = dossier / "calcul.inp"
        heure = wn.options.time
        heure.duration = 0
        heure.pattern_start = PROFIL.index(pointe) * 3600
        wntr.network.write_inpfile(wn, str(inp), units="CMH", version=2.2)
        heure.duration, heure.pattern_start = 24 * 3600, 0
        self.en = ENepanet()
        self.en.ENopen(str(inp), str(dossier / "calcul.rpt"), str(dossier / "calcul.bin"))
        self.en.ENopenH()
        self.pointe = pointe
        self.noeuds = {i: self.en.ENgetnodeindex(i) for i in wn.junction_name_list}
        self.tuyaux = {i: self.en.ENgetlinkindex(i) for i in wn.pipe_name_list}
        self.base = {i: self.en.ENgetnodevalue(k, EN.BASEDEMAND) for i, k in self.noeuds.items()}

    def lancer(self, poteau=None):
        """Pressions (m) à chaque noeud ; poteau = noeud où 60 m3/h sont ouverts."""
        if poteau:
            self.en.ENsetnodevalue(self.noeuds[poteau], EN.BASEDEMAND,
                                   self.base[poteau] + Q_POTEAU / self.pointe)
        self.en.ENinitH(10)                 # 10 = repart de zéro, sans fichier de résultats
        self.en.ENrunH()
        if poteau:
            self.en.ENsetnodevalue(self.noeuds[poteau], EN.BASEDEMAND, self.base[poteau])
        return {i: self.en.ENgetnodevalue(k, EN.PRESSURE) for i, k in self.noeuds.items()}

    def pente(self):
        """Perte de charge (m par km) dans chaque conduite, pour le dernier calcul."""
        return {i: self.en.ENgetlinkvalue(k, EN.HEADLOSS)
                / self.en.ENgetlinkvalue(k, EN.LENGTH) * 1000 for i, k in self.tuyaux.items()}

    def diametre(self, tuyau, dn):
        self.en.ENsetlinkvalue(self.tuyaux[tuyau], EN.DIAMETER, dn)

    def fermer(self):
        self.en.ENcloseH()
        self.en.ENclose()


def ouvrir_poteaux(calcul):
    """Ouvre un poteau à chaque noeud, l'un après l'autre. Rend la pression à chaque poteau."""
    return {n: calcul.lancer(n)[n] for n in calcul.noeuds}


def dimensionner(calcul, dn):
    """Ouvre un poteau à chaque noeud et grossit la conduite qui freine le plus, si besoin."""
    grossies, sans_solution = set(), set()
    while True:
        p = ouvrir_poteaux(calcul)
        faibles = sorted((n for n in p if p[n] < P_POTEAU and n not in sans_solution), key=p.get)
        if not faibles:
            return p, grossies
        for n in faibles:                   # du pire au moins mauvais ; souvent, le premier règle les suivants
            while calcul.lancer(n)[n] < P_POTEAU:
                pente = calcul.pente()
                possibles = [t for t in dn if dn[t] < DN_POSSIBLES[-1] and pente[t] > 0.01]
                if not possibles:           # même en DN maximal, il manque de la pression
                    sans_solution.add(n)
                    break
                t = max(possibles, key=pente.get)
                dn[t] = DN_POSSIBLES[DN_POSSIBLES.index(dn[t]) + 1]
                calcul.diametre(t, dn[t])
                calcul.diametre("ENTREE1", max(dn.values()))
                grossies.add(t)


# ================================================================ 4. symbologie QGIS
# Le style est rangé dans le GeoPackage : QGIS l'applique tout seul quand on ajoute les couches.
CLASSES = [                             # pression au poteau ouvert, en m
    (-1000, 10, "#a50026", "moins de 10 m : insuffisant"), (10, 15, "#f46d43", "10 à 15 m"),
    (15, 20, "#fdae61", "15 à 20 m"), (20, 30, "#fee090", "20 à 30 m"),
    (30, 50, "#abd9e9", "30 à 50 m"), (50, 1000, "#4575b4", "plus de 50 m")]
TRAITS = {100: ("#8c8c8c", 0.4), 150: ("#4d4d4d", 0.9), 200: ("#1a1a1a", 1.5), 250: ("#000000", 2.2)}


def symbole(k, genre, classe, **regles):
    """Un symbole QGIS. genre = marker, line ou fill."""
    options = "".join(f'<Option name="{c}" type="QString" value="{v}"/>' for c, v in regles.items())
    return (f'<symbol name="{k}" type="{genre}" alpha="1"><layer class="{classe}" enabled="1" pass="0">'
            f'<Option type="Map">{options}</Option></layer></symbol>')


def categories(champ, choix):
    """Rendu Catégorisé. choix = liste de (valeur, légende, symbole)."""
    lignes = "".join(f'<category value="{v}" symbol="{k}" label="{t}" render="true"/>'
                     for k, (v, t, _) in enumerate(choix))
    dessins = "".join(d for _, _, d in choix)
    return (f'<renderer-v2 type="categorizedSymbol" attr="{champ}"><categories>{lignes}</categories>'
            f'<symbols>{dessins}</symbols></renderer-v2>')


def etiquette(champ, taille, couleur, position):
    """Étiquettes simples, avec un contour blanc."""
    return (f'<labeling type="simple"><settings calloutType="simple"><text-style fieldName="{champ}" '
            f'isExpression="0" fontSize="{taille}" fontSizeUnit="Point" textColor="{couleur}" '
            f'fontWeight="75"><text-buffer bufferDraw="1" bufferSize="1" bufferSizeUnits="MM" '
            f'bufferColor="255,255,255,255"/></text-style><placement {position}/>'
            '<rendering displayAll="0" obstacle="0"/></settings></labeling>')


def styles():
    """Le style de chaque couche, au format QML de QGIS."""
    classes = "".join(f'<range lower="{a}" upper="{b}" symbol="{k}" label="{t}" render="true"/>'
                      for k, (a, b, _, t) in enumerate(CLASSES))
    ronds = "".join(symbole(k, "marker", "SimpleMarker", name="circle", color=c, size=2.4,
                            outline_color="#333333", outline_width=0.2)
                    for k, (_, _, c, _) in enumerate(CLASSES))
    noeuds = (f'<renderer-v2 type="graduatedSymbol" attr="P_POTEAU" graduatedMethod="GraduatedColor">'
              f'<ranges>{classes}</ranges><symbols>{ronds}</symbols></renderer-v2>')
    conduites = categories("DN", [
        (dn, f"DN {dn}", symbole(k, "line", "SimpleLine", line_color=c, line_width=e, capstyle="round"))
        for k, (dn, (c, e)) in enumerate(TRAITS.items())])
    carre = symbole(0, "marker", "SimpleMarker", name="square", size=5, color="#08306b",
                    outline_color="#ffffff", outline_width=0.4)
    baches = f'<renderer-v2 type="singleSymbol"><symbols>{carre}</symbols></renderer-v2>'
    bilan = categories("if(&quot;ALERTE&quot;='rien','rien','alerte')", [
        ("rien", "Quartier sans alerte", symbole(0, "fill", "SimpleFill", style="no",
                                                 outline_color="#222222", outline_width=0.5)),
        ("alerte", "Quartier avec une alerte", symbole(1, "fill", "SimpleFill", style="no",
                                                       outline_color="#d7191c", outline_width=0.9))])
    fin = {"noeuds": noeuds, "conduites": conduites,
           "baches": baches,
           "bilan": bilan + etiquette("QUARTIER", 10, "20,20,20,255", 'placement="1" quadOffset="4"')}
    return {c: "<!DOCTYPE qgis PUBLIC 'http://mrcc.com/qgis.dtd' 'SYSTEM'>"
               f'<qgis version="3.44" styleCategories="Symbology|Labeling" labelsEnabled="{int("<labeling" in q)}">'
               f"{q}</qgis>" for c, q in fin.items()}


def ranger_styles(resultat):
    """Écrit les styles dans la table layer_styles, celle que QGIS lit à l'ouverture."""
    base = sqlite3.connect(resultat)
    base.execute("""CREATE TABLE layer_styles (id INTEGER PRIMARY KEY AUTOINCREMENT NOT NULL,
        f_table_catalog TEXT(256), f_table_schema TEXT(256), f_table_name TEXT(256),
        f_geometry_column TEXT(256), styleName TEXT(30), styleQML TEXT, styleSLD TEXT,
        useAsDefault BOOLEAN, description TEXT, owner TEXT(30), ui TEXT(30),
        update_time DATETIME DEFAULT (strftime('%Y-%m-%dT%H:%M:%fZ','now')))""")
    base.execute("INSERT INTO gpkg_contents (table_name, data_type, identifier) "
                 "VALUES ('layer_styles', 'attributes', 'layer_styles')")
    geometrie = dict(base.execute("SELECT table_name, column_name FROM gpkg_geometry_columns"))
    for couche, qml in styles().items():
        if couche in geometrie:
            base.execute("INSERT INTO layer_styles (f_table_catalog, f_table_schema, f_table_name, "
                         "f_geometry_column, styleName, styleQML, styleSLD, useAsDefault, description, owner) "
                         "VALUES ('', '', ?, ?, ?, ?, '', 1, '', '')",
                         (couche, geometrie[couche], couche, qml))
    base.commit()
    base.close()


# ================================================================ 5. un quartier, puis tous
def nom_fichier(nom):
    sans_accent = unicodedata.normalize("NFKD", nom.replace("œ", "oe")).encode("ascii", "ignore").decode()
    return re.sub(r"\W+", "_", sans_accent).strip("_")


def hypotheses(ville, departement):
    """Litres par jour et par logement, puis fuites en m3 par km et par jour."""
    if ville in VILLES:                     # chiffres locaux, tous usages (2024 a 366 jours)
        _, m3, logements = VILLES[ville]
        return round(m3 / 366 / logements * 1000), FUITES_NANCY
    _, habitants, logements = DEPARTEMENTS[departement]
    return round(CONSO_HAB * habitants / logements), FUITES_FRANCE


def traiter(ville, nom, polygone, g, batiments, conso, pertes):
    net, relie = reseau_quartier(g, polygone)
    ha = polygone.area / 10000
    noeuds = sorted(net)
    habitat = logements_par_noeud(batiments, polygone, noeuds) if noeuds else {}
    logements = sum(habitat.values())
    ligne = {"VILLE": ville, "QUARTIER": nom, "SURF_HA": round(ha, 1), "LOGEMENTS": logements}
    if net.number_of_edges() < 2:
        return ligne | {"ALERTE": "pas assez de rues"}, None, None, None

    ids = {n: f"J{i}" for i, n in enumerate(noeuds, 1)}
    alti = dict(zip(noeuds, altitudes(noeuds)))
    entrees = choisir_entrees(net, g)
    km = net.size("long") / 1000
    m3j = logements * conso / 1000 + pertes * km

    antennes = {frozenset(e) for e in nx.bridges(net)}
    aretes = list(net.edges(data=True))
    dn = {f"P{k}": DN_ANTENNE if frozenset((a, b)) in antennes else DN_BOUCLE
          for k, (a, b, _) in enumerate(aretes, 1)}
    demande = {}                            # logements du noeud + fuites de ses demi-conduites
    for n in noeuds:
        fuites = pertes * net.degree(n, weight="long") / 2 / 1000
        demande[n] = (habitat[n] * conso / 1000 + fuites) / 86400
    calcul = Calcul(modele(net, ids, alti, entrees[:1], dn, demande), SORTIE)
    p_feu, grossies = dimensionner(calcul, dn)
    p_pointe = calcul.lancer()
    calcul.fermer()
    p_feu_n = {1: p_feu}                    # mêmes diamètres, avec 2 puis 3 entrées
    for k in range(2, len(entrees) + 1):
        calcul = Calcul(modele(net, ids, alti, entrees[:k], dn, demande), SORTIE)
        p_feu_n[k] = ouvrir_poteaux(calcul)
        calcul.fermer()
    wntr.network.write_inpfile(modele(net, ids, alti, entrees[:1], dn, demande),
                               str(SORTIE / f"{nom_fichier(ville)}_{nom_fichier(nom)}.inp"), units="LPM", version=2.2)

    haut, bas = max(alti.values()), min(alti.values())
    alertes = []
    if not logements:
        alertes.append("aucun logement")
    if ha > SURFACE_MAX:
        alertes.append("trop grand pour une seule entrée")
    if haut - bas > DENIVELE_MAX:
        alertes.append("à couper en étages de pression")
    if min(p_feu.values()) < P_POTEAU:
        alertes.append("poteau sous 10 m")
    if relie < 0.95:
        alertes.append(f"{100 * (1 - relie):.0f} % des rues non reliées")
    pire = min(p_feu, key=p_feu.get)
    longueurs = {f"P{k}": d["long"] for k, (_, _, d) in enumerate(aretes, 1)}
    ligne |= {
        "KM": round(km, 2), "NB_CONDUIT": len(aretes), "NB_NOEUDS": len(ids),
        "BOUCLES": len(aretes) - len(ids) + 1, "DENIVELE": round(haut - bas, 1),
        "M3_JOUR": round(m3j, 1), "CHARGE": round(haut + P_ENTREE, 1),
        "P_MIN_7H": round(min(p_pointe.values()), 1), "P_MAX_NUIT": round(haut + P_ENTREE - bas, 1),
        "P_POTEAU": round(p_feu[pire], 1), "NOEUD_PIRE": pire,
        **{f"P_POT_{k}E": round(min(p.values()), 1) for k, p in p_feu_n.items() if k > 1},
        "KM_GROSSI": round(sum(longueurs[t] for t in grossies) / 1000, 2),
        "DN_MAX": max(dn.values()), "ENTREE_X": entrees[0][0], "ENTREE_Y": entrees[0][1],
        "ALERTE": ", ".join(alertes) or "rien"}
    conduites = gpd.GeoDataFrame(
        [{"VILLE": ville, "QUARTIER": nom, "ID_C": f"P{k}", "LONG": round(d["long"], 1), "DN": dn[f"P{k}"],
          "ANTENNE": int(frozenset((a, b)) in antennes), "GROSSIE": int(f"P{k}" in grossies),
          "HORS": d["hors"], "PONT": d["pont"], "geometry": d["geom"]} for k, (a, b, d) in enumerate(aretes, 1)],
        crs="EPSG:2154")
    points = gpd.GeoDataFrame(
        [{"VILLE": ville, "QUARTIER": nom, "ID_N": i, "ALTI": round(alti[n], 2), "LOGEMENTS": habitat[n],
          "P_7H": round(p_pointe[i], 2), "P_POTEAU": round(p_feu[i], 2),
          **{f"P_POT_{k}E": round(p[i], 2) for k, p in p_feu_n.items() if k > 1},
          "ENTREE": int(n == entrees[0]), "geometry": Point(n)}
         for n, i in ids.items()], crs="EPSG:2154")
    n = entrees[0]                          # la carte montre seulement l'entrée du modèle
    baches = gpd.GeoDataFrame(
        [{"VILLE": ville, "QUARTIER": nom, "ID_B": "BACHE1", "NOEUD": ids[n],
          "CHARGE": round(haut + P_ENTREE, 1), "ALTI": round(alti[n], 2), "geometry": Point(n)}], crs="EPSG:2154")
    return ligne, conduites, points, baches


def demander(question, noms, tous=None):
    """Affiche une liste numérotée et rend les noms choisis au clavier."""
    print(f"\n{question}\n")
    if tous:
        print(f"   0. {tous}")
    for i, nom in enumerate(noms, 1):
        print(f"  {i:2}. {nom}")
    aide = "Tape un numéro, ou plusieurs séparés par une virgule (ex. 3,5) : " if tous else "Tape un numéro : "
    while True:
        reponse = input(f"\n{aide}")
        numeros = [int(n) for n in re.findall(r"\d+", reponse)]
        if numeros and max(numeros) <= len(noms) and (tous or (len(numeros) == 1 and numeros[0] > 0)):
            break
        print(f"Je n'ai pas compris « {reponse} ». Regarde les numéros de la liste.")
    return list(noms) if 0 in numeros else [noms[n - 1] for n in sorted(set(numeros))]


def simple(texte):
    return nom_fichier(texte).lower().replace("_", " ")


def choisir_commune(departement):
    """Demande les premières lettres d'une commune. Rend son nom et son code INSEE."""
    t = communes(departement)
    noms = {code: nom for nom, (code, _, _) in VILLES.items()}      # mêmes noms que dans tes résultats
    numero = DEPARTEMENTS[departement][0]
    while True:
        cherche = simple(input(f"\nQuelle commune ({departement}) ? Tape les premières lettres : "))
        propres = t.NOM.map(simple)
        trouve = t[propres == cherche]
        if trouve.empty and cherche:
            trouve = t[propres.str.startswith(cherche)]
        if trouve.empty and cherche:
            trouve = t[propres.str.contains(cherche, regex=False)]
        if trouve.empty:
            print("Aucune commune avec ces lettres.")
        elif len(trouve) > 30:
            print(f"{len(trouve)} communes possibles : tape quelques lettres de plus.")
        else:
            choix = trouve.NOM.iloc[0]
            if len(trouve) > 1:
                choix = demander("Laquelle ?", list(trouve.NOM))[0]
            code = trouve.CODE[trouve.NOM == choix].iloc[0]
            return noms.get(code, f"{choix} ({numero})"), code


def garder_anciens(nouveau, resultat, couche):
    """Ajoute les quartiers déjà calculés lors des lancements précédents."""
    if not resultat.exists() or couche not in list(gpd.list_layers(resultat).name):
        return nouveau
    ancien = gpd.read_file(resultat, layer=couche)
    if "NUMERO" in ancien:                  # fichier d'une ancienne version : 3 bâches par quartier
        ancien = ancien[ancien.NUMERO == 1].drop(columns="NUMERO")
    if "ENTREE" in ancien:
        ancien["ENTREE"] = (ancien.ENTREE == 1).astype(int)
    refaits = set(zip(nouveau.VILLE, nouveau.QUARTIER))
    ancien = ancien[[q not in refaits for q in zip(ancien.VILLE, ancien.QUARTIER)]]
    if ancien.empty:
        return nouveau
    return pd.concat([nouveau, ancien]).sort_values(["VILLE", "QUARTIER"], kind="stable").reset_index(drop=True)


def main():
    CACHE.mkdir(exist_ok=True)
    SORTIE.mkdir(exist_ok=True)
    departement = demander("Quel département ?", list(DEPARTEMENTS))[0]
    ville, code = choisir_commune(departement)
    dossier = CACHE / nom_fichier(ville)
    quartiers = quartiers_ville(code, dossier)
    if len(quartiers) == 1:
        choix = list(quartiers.QUARTIER)
        print(f"\n{ville} n'est pas découpée en quartiers : le calcul porte sur toute la commune.")
    else:
        choix = demander(f"Quel quartier de {ville} ?", sorted(quartiers.QUARTIER), "Tous les quartiers")

    conso, pertes = hypotheses(ville, departement)
    print(f"\n{ville} : {conso} L/j par logement, {pertes} m3 de fuites par km et par jour")
    x1, y1, x2, y2 = quartiers.total_bounds
    emprise = {"BBOX": f"{x1 - 300:.0f},{y1 - 300:.0f},{x2 + 300:.0f},{y2 + 300:.0f},EPSG:2154"}
    g = graphe_rues(couche_ign("BDTOPO_V3:troncon_de_route", dossier / "rues.gpkg", emprise))
    batiments = couche_ign("BDTOPO_V3:batiment", dossier / "batiments.gpkg", emprise)
    quartiers["geometry"] = [zone_batie(z, batiments) if z.area > SURFACE_MAX * 10000 else z
                             for z in quartiers.geometry]

    bilan, conduites, points, baches = [], [], [], []
    for nom, polygone in sorted(zip(quartiers.QUARTIER, quartiers.geometry), key=lambda q: q[0]):
        if nom not in choix:
            continue
        debut = time.time()
        ligne, c, p, b = traiter(ville, nom, polygone, g, batiments, conso, pertes)
        bilan.append(ligne)
        conduites.append(c)
        points.append(p)
        baches.append(b)
        print(f"  {nom} : {ligne.get('KM', 0)} km, {ligne['ALERTE']} ({time.time() - debut:.0f} s)")

    tableau = pd.DataFrame(bilan)
    entiers = ["NB_CONDUIT", "NB_NOEUDS", "BOUCLES", "DN_MAX"]
    entiers = {c: "Int64" for c in entiers if c in tableau}
    tableau = tableau.astype(entiers)
    carte = quartiers.merge(tableau, on="QUARTIER")
    couches = {"bilan": carte[[*tableau.columns, "geometry"]]}
    if any(c is not None for c in conduites):
        couches["conduites"] = pd.concat([c for c in conduites if c is not None], ignore_index=True)
        couches["noeuds"] = pd.concat([p for p in points if p is not None], ignore_index=True)
        couches["baches"] = pd.concat([b for b in baches if b is not None], ignore_index=True)
    resultat = SORTIE / "resultats.gpkg"
    couches = {nom: garder_anciens(c, resultat, nom) for nom, c in couches.items()}
    couches["bilan"] = couches["bilan"].astype(entiers)
    try:
        couches["bilan"].drop(columns="geometry").to_csv(
            SORTIE / "bilan_quartiers.csv", index=False, encoding="utf-8-sig", sep=";", decimal=",")
        resultat.unlink(missing_ok=True)
    except PermissionError as e:
        sys.exit(f"{e.filename} est ouvert : ferme QGIS et Excel, puis relance.")
    for nom, c in couches.items():
        c.to_file(resultat, layer=nom, driver="GPKG")
    ranger_styles(resultat)
    for f in SORTIE.glob("calcul.*"):
        f.unlink()

    print()
    print(tableau.reindex(columns=["QUARTIER", "KM", "NB_NOEUDS", "LOGEMENTS", "DENIVELE", "P_MIN_7H",
                                   "P_MAX_NUIT", "P_POTEAU", "P_POT_2E", "P_POT_3E", "ALERTE"]).to_string(index=False))
    print(f"\nTout est dans le dossier « {SORTIE} » : {len(couches['bilan'])} quartier(s) calculé(s) en tout.")


if __name__ == "__main__":
    main()
