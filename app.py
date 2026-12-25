"""API des séances de CinéProche.

Les horaires viennent d'API Cinéma (https://api-cinema.com), une source autorisée. L'offre gratuite est limitée
à 100 demandes par semaine : tout est donc gardé en cache sur disque et un plafond protège le quota.
"""
import json
import math
import os
import re
import sqlite3
import time
import unicodedata
from contextlib import closing
from datetime import date, timedelta

import requests
from flask import Flask, jsonify, request

app = Flask(__name__)

API_URL = os.environ.get('API_CINEMA_URL', 'https://api.api-cinema.com/v1')
API_KEY = os.environ.get('API_CINEMA_KEY', '').strip()
CACHE_DB = os.environ.get('CACHE_DB', 'seances.db')
MAX_PAR_JOUR = int(os.environ.get('API_CINEMA_MAX_JOUR', '30'))
MAX_PAR_SEMAINE = int(os.environ.get('API_CINEMA_MAX_SEMAINE', '95'))

JOUR = 86400
DUREE_PROGRAMME = JOUR           # la source relit les programmes environ une fois par jour
DUREE_PROGRAMME_SECOURS = 3 * JOUR  # vieux programme accepté si la source ne répond pas
DUREE_CINEMAS = 30 * JOUR
PAUSE_APRES_ECHEC = 300
PAR_PAGE = 50                    # maximum de l'offre gratuite
MAX_PAGES = 4
MAX_JOURS = 7
RAYON_KM = 10                    # maximum de l'offre gratuite

MOTS_VIDES = {'le', 'la', 'les', 'l', 'du', 'de', 'des', 'd', 'a', 'au', 'et', 'cinema', 'cinemas', 'cine', 'theatre'}
ENSEIGNES = {'ugc', 'pathe', 'gaumont', 'mk2', 'cgr', 'megarama', 'kinepolis', 'cineville', 'multiplexe', 'cite'}


class SourceIndisponible(Exception):
    """La source ne peut pas répondre : clé absente, quota atteint, panne."""


# ---------------------------------------------------------------- cache sur disque, partagé par les processus
def base():
    connexion = sqlite3.connect(CACHE_DB, timeout=10)
    connexion.executescript('''
        CREATE TABLE IF NOT EXISTS cache (cle TEXT PRIMARY KEY, valeur TEXT NOT NULL, ts REAL NOT NULL);
        CREATE TABLE IF NOT EXISTS cinemas (id TEXT PRIMARY KEY, nom TEXT, adresse TEXT, lat REAL, lng REAL, ts REAL);
        CREATE TABLE IF NOT EXISTS zones (lat REAL, lng REAL, rayon REAL, ts REAL);
        CREATE TABLE IF NOT EXISTS appels (ts REAL NOT NULL);
    ''')
    return connexion


def lire_cache(cle, duree):
    with closing(base()) as db:
        ligne = db.execute('SELECT valeur FROM cache WHERE cle = ? AND ts > ?', (cle, time.time() - duree)).fetchone()
    return json.loads(ligne[0]) if ligne else None


def ecrire_cache(cle, valeur):
    maintenant = time.time()
    with closing(base()) as db, db:
        db.execute('REPLACE INTO cache VALUES (?, ?, ?)', (cle, json.dumps(valeur, ensure_ascii=False), maintenant))
        db.execute('DELETE FROM cache WHERE ts < ?', (maintenant - DUREE_CINEMAS,))


# ---------------------------------------------------------------- appels à la source
def reserver_appel():
    """Compte l'appel avant de le faire, ou refuse si le plafond est atteint."""
    maintenant = time.time()
    with closing(base()) as db, db:
        db.execute('BEGIN IMMEDIATE')
        db.execute('DELETE FROM appels WHERE ts < ?', (maintenant - 7 * JOUR,))
        semaine = db.execute('SELECT COUNT(*) FROM appels').fetchone()[0]
        jour = db.execute('SELECT COUNT(*) FROM appels WHERE ts > ?', (maintenant - JOUR,)).fetchone()[0]
        if semaine >= MAX_PAR_SEMAINE or jour >= MAX_PAR_JOUR:
            raise SourceIndisponible('quota')
        db.execute('INSERT INTO appels VALUES (?)', (maintenant,))


def mettre_en_pause(secondes):
    ecrire_cache('pause', time.time() + secondes)


def duree_pause(reponse):
    try:
        return min(JOUR, max(PAUSE_APRES_ECHEC, int(reponse.headers.get('Retry-After', ''))))
    except ValueError:
        return PAUSE_APRES_ECHEC


def appeler(chemin, **parametres):
    if not API_KEY:
        raise SourceIndisponible('cle_absente')
    if (lire_cache('pause', JOUR) or 0) > time.time():
        raise SourceIndisponible('pause')
    reserver_appel()
    try:
        reponse = requests.get(f'{API_URL}{chemin}', params=parametres, timeout=15,
                               headers={'Authorization': f'Bearer {API_KEY}'})
    except requests.RequestException as erreur:
        mettre_en_pause(PAUSE_APRES_ECHEC)
        app.logger.warning('API Cinéma injoignable : %s', type(erreur).__name__)
        raise SourceIndisponible('panne') from erreur
    if reponse.status_code == 404:
        return {'data': [], 'meta': {}}
    if not reponse.ok:
        mettre_en_pause(duree_pause(reponse))
        app.logger.warning('API Cinéma a répondu %s', reponse.status_code)
        raise SourceIndisponible('panne')
    try:
        return reponse.json()
    except ValueError as erreur:
        raise SourceIndisponible('panne') from erreur


# ---------------------------------------------------------------- cinémas
def normaliser(texte):
    texte = unicodedata.normalize('NFD', str(texte or '').lower())
    texte = ''.join(c for c in texte if unicodedata.category(c) != 'Mn')
    return re.sub(r'[^a-z0-9]+', ' ', texte).split()


def distance_km(lat1, lng1, lat2, lng2):
    a = (math.sin(math.radians(lat2 - lat1) / 2) ** 2
         + math.cos(math.radians(lat1)) * math.cos(math.radians(lat2)) * math.sin(math.radians(lng2 - lng1) / 2) ** 2)
    return 12742 * math.asin(math.sqrt(a))


def score_cinema(nom, cinema, distance):
    """Note de ressemblance entre le cinéma de Google et celui de la source, ou None si ce n'est pas le même."""
    cherche = set(normaliser(nom)) - MOTS_VIDES
    trouve = set(normaliser(cinema['nom'])) - MOTS_VIDES
    communs = cherche & trouve
    distinctifs = communs - ENSEIGNES
    tres_proche = distance <= 0.15 and (communs or not (cherche - ENSEIGNES) or not (trouve - ENSEIGNES))
    if not distinctifs and not tres_proche:
        return None
    return 2 * len(communs) / max(1, min(len(cherche), len(trouve))) - distance


def chercher_en_cache(nom, lat, lng):
    limite = time.time() - DUREE_CINEMAS
    with closing(base()) as db:
        lignes = db.execute('SELECT id, nom, adresse, lat, lng FROM cinemas WHERE ts > ? AND ABS(lat - ?) < 0.02 '
                            'AND ABS(lng - ?) < 0.03', (limite, lat, lng)).fetchall()
    meilleur, meilleure_note = None, None
    for ligne in lignes:
        cinema = dict(zip(('id', 'nom', 'adresse', 'lat', 'lng'), ligne))
        distance = distance_km(lat, lng, cinema['lat'], cinema['lng'])
        note = score_cinema(nom, cinema, distance) if distance <= 1 else None
        if note is not None and (meilleure_note is None or note > meilleure_note):
            meilleur, meilleure_note = cinema, note
    return meilleur


def zone_connue(lat, lng):
    limite = time.time() - DUREE_CINEMAS
    with closing(base()) as db:
        zones = db.execute('SELECT lat, lng, rayon FROM zones WHERE ts > ?', (limite,)).fetchall()
    return any(distance_km(lat, lng, z[0], z[1]) <= z[2] for z in zones)


def charger_zone(lat, lng):
    """Demande les cinémas autour d'un point et retient jusqu'à quelle distance la liste est complète."""
    reponse = appeler('/cinemas', country='FR', near=f'{lat:.5f},{lng:.5f}', radius_km=RAYON_KM, limit=PAR_PAGE)
    cinemas = [c for c in reponse.get('data') or [] if c.get('lat') is not None and c.get('lng') is not None]
    distances = [distance_km(lat, lng, c['lat'], c['lng']) for c in cinemas]
    if len(reponse.get('data') or []) < PAR_PAGE:
        rayon = RAYON_KM - 1
    elif distances == sorted(distances):
        rayon = max(0, distances[-1] - 1)
    else:
        rayon = 0
    maintenant = time.time()
    with closing(base()) as db, db:
        db.executemany('REPLACE INTO cinemas VALUES (?, ?, ?, ?, ?, ?)',
                       [(str(c['id']), c.get('name') or '', c.get('address') or '', c['lat'], c['lng'], maintenant)
                        for c in cinemas])
        db.execute('INSERT INTO zones VALUES (?, ?, ?, ?)', (lat, lng, rayon, maintenant))


def trouver_cinema(nom, lat, lng):
    cinema = chercher_en_cache(nom, lat, lng)
    if cinema or zone_connue(lat, lng):
        return cinema
    charger_zone(lat, lng)
    return chercher_en_cache(nom, lat, lng)


# ---------------------------------------------------------------- séances
def horaire(seance):
    version = str(seance.get('version') or '').upper()
    lien = str(seance.get('bookingUrl') or '')
    return {
        'startsAt': str(seance.get('startsAt') or '')[:19],
        'diffusionVersion': '' if version == 'UNKNOWN' else version,
        'bookingUrl': lien if lien.startswith('https://') else '',
    }


def grouper_par_film(seances):
    films = {}
    for seance in seances:
        film = seance.get('movie') or {}
        titre = film.get('title')
        if not titre:
            continue
        cle = seance.get('movieId') or titre
        films.setdefault(cle, {'title': titre, 'tmdbId': film.get('tmdbId'), 'showtimes': []})
        films[cle]['showtimes'].append(horaire(seance))
    return list(films.values())


def jours_complets(seances, debut, fin, derniere_page):
    """Jours dont toutes les séances sont arrivées, alors que la source répond page par page."""
    dates = [str(s.get('startsAt') or '')[:10] for s in seances]
    jours = [(debut + timedelta(days=i)).isoformat() for i in range((fin - debut).days + 1)]
    if derniere_page:
        # Le dernier jour demandé n'est retenu que s'il a des séances : la borne de fin peut être exclue.
        return [j for j in jours if j < fin.isoformat() or j in dates]
    if not dates or dates != sorted(dates):
        return []
    return [j for j in jours if j < dates[-1]]


def charger_programme(cinema_id, debut, jours):
    """Demande le programme jusqu'à avoir en entier le premier jour, et garde en cache chaque jour complet."""
    fin = debut + timedelta(days=jours + 1)
    seances, curseur = [], None
    for _ in range(MAX_PAGES):
        parametres = {'from': debut.isoformat(), 'to': fin.isoformat(), 'upcoming': 'true',
                      'include': 'movie', 'limit': PAR_PAGE}
        if curseur:
            parametres['cursor'] = curseur
        reponse = appeler(f'/cinemas/{cinema_id}/showtimes', **parametres)
        seances += [s for s in reponse.get('data') or [] if not s.get('removedAt')]
        curseur = (reponse.get('meta') or {}).get('nextCursor')
        complets = jours_complets(seances, debut, fin, not curseur)
        if complets or not curseur:
            break
    # Programme plus long que le nombre de pages permis : on garde ce qu'on a pour le premier jour.
    for jour in complets or [debut.isoformat()]:
        du_jour = [s for s in seances if str(s.get('startsAt') or '').startswith(jour)]
        ecrire_cache(f'programme|{cinema_id}|{jour}', grouper_par_film(du_jour))


def programme(cinema_id, jour, jours=1):
    """Films d'un cinéma pour un jour ; `jours` élargit la demande pour remplir le cache d'avance."""
    cle = f'programme|{cinema_id}|{jour.isoformat()}'
    films = lire_cache(cle, DUREE_PROGRAMME)
    if films is not None:
        return films
    try:
        charger_programme(cinema_id, jour, jours)
    except SourceIndisponible:
        films = lire_cache(cle, DUREE_PROGRAMME_SECOURS)
        if films is None:
            raise
        return films
    return lire_cache(cle, DUREE_PROGRAMME) or []


def seances_du_film(tmdb_id, lat, lng, jour):
    """Cinémas qui passent un film autour d'un point, aujourd'hui et demain, du plus proche au plus loin."""
    lat, lng = round(lat, 2), round(lng, 2)
    cle = f'film|{tmdb_id}|{lat}|{lng}|{jour.isoformat()}'
    resultat = lire_cache(cle, JOUR / 2)
    if resultat is not None:
        return resultat
    cinemas, recues = {}, 0
    for _ in range(MAX_PAGES):
        reponse = appeler('/showtimes', country='FR', tmdb_id=tmdb_id, near=f'{lat},{lng}', radius_km=RAYON_KM,
                          upcoming='true', include='cinema', limit=PAR_PAGE, offset=recues,
                          **{'from': jour.isoformat(), 'to': (jour + timedelta(days=2)).isoformat()})
        page = reponse.get('data') or []
        recues += len(page)
        for seance in page:
            ajouter_seance_du_film(cinemas, seance, lat, lng, jour)
        if len(page) < PAR_PAGE:
            break
    resultat = sorted(cinemas.values(), key=lambda c: c['distanceKm'])
    ecrire_cache(cle, resultat)
    return resultat


def ajouter_seance_du_film(cinemas, seance, lat, lng, jour):
    cinema = seance.get('cinema') or {}
    date_seance = str(seance.get('startsAt') or '')[:10]
    permises = (jour.isoformat(), (jour + timedelta(days=1)).isoformat())
    if seance.get('removedAt') or date_seance not in permises or cinema.get('lat') is None or cinema.get('lng') is None:
        return
    fiche = cinemas.setdefault(cinema.get('id'), {
        'id': cinema.get('id'), 'name': cinema.get('name') or '', 'address': cinema.get('address') or '',
        'lat': cinema['lat'], 'lng': cinema['lng'],
        'distanceKm': round(distance_km(lat, lng, cinema['lat'], cinema['lng']), 2), 'showtimes': [],
    })
    fiche['showtimes'].append(horaire(seance))


# ---------------------------------------------------------------- routes
def lire_position():
    try:
        lat, lng = float(request.args.get('lat', '')), float(request.args.get('lng', ''))
    except ValueError:
        return None
    return (lat, lng) if -90 <= lat <= 90 and -180 <= lng <= 180 else None


def lire_date():
    try:
        return date.fromisoformat(request.args.get('date') or date.today().isoformat())
    except ValueError:
        return None


def lire_id():
    cinema_id = request.args.get('id', '')
    return cinema_id if re.fullmatch(r'[\w-]{1,120}', cinema_id, re.ASCII) else None


def demande_invalide(message):
    return jsonify({'error': message}), 400


@app.errorhandler(SourceIndisponible)
def source_indisponible(erreur):
    return jsonify({'error': 'Séances indisponibles', 'raison': str(erreur)}), 503


@app.get('/')
def index():
    return jsonify({'status': 'ok', 'message': 'CinéProche API', 'seances': bool(API_KEY)})


@app.get('/search-cinema')
def search_cinema():
    nom, position = request.args.get('name', '').strip(), lire_position()
    if not nom or not position:
        return demande_invalide('name, lat et lng obligatoires')
    cinema = trouver_cinema(nom, *position)
    if not cinema:
        return jsonify({'id': None, 'message': 'Cinéma non trouvé'})
    return jsonify({'id': cinema['id'], 'name': cinema['nom'], 'address': cinema['adresse']})


def seances_autour(tmdb_id, position, jour):
    if not position or not re.fullmatch(r'[0-9]{1,10}', tmdb_id):
        return demande_invalide('tmdb_id, lat et lng obligatoires')
    return jsonify({'date': jour.isoformat(), 'cinemas': seances_du_film(tmdb_id, *position, jour)})


@app.get('/seances')
def seances():
    """Programme d'un cinéma (id), ou cinémas qui passent un film autour d'un point (tmdb_id, lat, lng)."""
    jour = lire_date()
    if not jour:
        return demande_invalide('date invalide')
    if request.args.get('tmdb_id'):
        return seances_autour(request.args['tmdb_id'], lire_position(), jour)
    cinema_id = lire_id()
    if not cinema_id:
        return demande_invalide('id manquant ou invalide')
    return jsonify({'cinema_id': cinema_id, 'date': jour.isoformat(), 'seances': programme(cinema_id, jour)})


@app.get('/seances-auto')
def seances_auto():
    """Programme du premier jour qui a des séances, à partir de la date demandée."""
    cinema_id, debut = lire_id(), lire_date()
    if not cinema_id or not debut:
        return demande_invalide('id ou date invalide')
    jours = min(MAX_JOURS, max(0, request.args.get('days', MAX_JOURS, type=int)))
    trouve, films = debut, []
    for i in range(jours + 1):
        films = programme(cinema_id, debut + timedelta(days=i), max(1, jours - i))
        if films:
            trouve = debut + timedelta(days=i)
            break
    return jsonify({'cinema_id': cinema_id, 'requested_date': debut.isoformat(), 'date': trouve.isoformat(),
                    'auto': True, 'seances': films})


if __name__ == '__main__':
    app.run(debug=False, host='127.0.0.1', port=int(os.environ.get('PORT', '8080')))
