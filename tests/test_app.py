"""Tests hors ligne : la source est remplacée par des réponses inventées au format de sa documentation."""
import os
import sys
import tempfile
import unittest
from datetime import date, timedelta
from unittest import mock

import requests

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as api  # noqa: E402

AUJ = date.today()
CINEMAS = [
    {'id': 'c1', 'name': 'UGC Ciné Cité Exemple', 'address': '1 rue A', 'lat': 48.8500, 'lng': 2.3500},
    {'id': 'c2', 'name': 'Le Rex Exemple', 'address': '2 rue B', 'lat': 48.8600, 'lng': 2.3600},
]


def seance(jour, heure, film='Film A', version='VOST', **plus):
    return {'startsAt': f'{jour.isoformat()}T{heure}:00', 'version': version, 'movieId': film,
            'movie': {'title': film, 'tmdbId': 7}, 'bookingUrl': 'https://exemple.test/resa', **plus}


def reponse(data, statut=200, entetes=None, **meta):
    r = mock.Mock(status_code=statut, ok=statut < 400, headers=entetes or {})
    r.json.return_value = {'data': data, 'meta': meta}
    return r


class Base(unittest.TestCase):
    def setUp(self):
        dossier = tempfile.TemporaryDirectory()
        self.addCleanup(dossier.cleanup)
        for nom, valeur in {'CACHE_DB': os.path.join(dossier.name, 'c.db'), 'API_KEY': 'cle-inventee'}.items():
            p = mock.patch.object(api, nom, valeur)
            p.start()
            self.addCleanup(p.stop)
        p = mock.patch.object(api.requests, 'get')
        self.get = p.start()
        self.addCleanup(p.stop)
        self.client = api.app.test_client()


class Cinemas(Base):
    def chercher(self, nom, lat, lng):
        return self.client.get('/search-cinema', query_string={'name': nom, 'lat': lat, 'lng': lng})

    def test_un_seul_appel_pour_toute_la_zone(self):
        self.get.return_value = reponse(CINEMAS)
        self.assertEqual(self.chercher('UGC Exemple', 48.8501, 2.3501).json['id'], 'c1')
        self.assertEqual(self.chercher('Cinéma Le Rex Exemple', 48.8601, 2.3601).json['id'], 'c2')
        self.assertIsNone(self.chercher('Studio Inconnu', 48.8700, 2.3700).json['id'])
        self.assertEqual(self.get.call_count, 1)

    def test_ne_confond_pas_deux_salles_de_la_meme_enseigne(self):
        self.get.return_value = reponse([{**CINEMAS[0], 'name': 'UGC Danton'}])
        self.assertIsNone(self.chercher('UGC Odéon', 48.8520, 2.3500).json['id'])

    def test_parametres_invalides(self):
        for lat in ('abc', 'nan', '95'):
            self.assertEqual(self.chercher('Rex', lat, 2).status_code, 400)


class Seances(Base):
    def test_format_et_cache(self):
        self.get.return_value = reponse([seance(AUJ, '20:30'), seance(AUJ, '22:00', version='UNKNOWN'),
                                         seance(AUJ, '18:00', removedAt='2026-01-01')])
        r = self.client.get(f'/seances?id=c1&date={AUJ}').json
        self.assertEqual(r['seances'][0]['title'], 'Film A')
        self.assertEqual([h['diffusionVersion'] for h in r['seances'][0]['showtimes']], ['VOST', ''])
        self.client.get(f'/seances?id=c1&date={AUJ}')
        self.assertEqual(self.get.call_count, 1)

    def test_page_coupee_en_cours_de_journee(self):
        demain = AUJ + timedelta(days=1)
        self.get.side_effect = [reponse([seance(AUJ, '14:00')], nextCursor='x'),
                                reponse([seance(AUJ, '21:00'), seance(demain, '10:00')], nextCursor='y')]
        films = self.client.get(f'/seances?id=c1&date={AUJ}').json['seances']
        self.assertEqual(len(films[0]['showtimes']), 2)
        self.assertEqual(self.get.call_args.kwargs['params']['cursor'], 'x')

    def test_auto_saute_les_jours_vides_sans_nouvel_appel(self):
        apres = AUJ + timedelta(days=2)
        self.get.return_value = reponse([seance(apres, '20:00')])
        r = self.client.get(f'/seances-auto?id=c1&date={AUJ}&days=500').json
        self.assertEqual(r['date'], apres.isoformat())
        self.assertEqual(self.get.call_count, 1)

    def test_lien_de_reservation_non_https_ignore(self):
        self.get.return_value = reponse([seance(AUJ, '20:30', bookingUrl='javascript:alert(1)')])
        r = self.client.get(f'/seances?id=c1&date={AUJ}').json
        self.assertEqual(r['seances'][0]['showtimes'][0]['bookingUrl'], '')

    def test_film_autour_d_un_point(self):
        self.get.return_value = reponse([seance(AUJ, '20:00', cinema=CINEMAS[1]), seance(AUJ, '21:00', cinema=CINEMAS[0]),
                                         seance(AUJ + timedelta(days=5), '21:00', cinema=CINEMAS[0])])
        url = '/seances?tmdb_id=7&lat=48.85&lng=2.35'
        cinemas = self.client.get(url).json['cinemas']
        self.assertEqual([c['id'] for c in cinemas], ['c1', 'c2'])
        self.assertEqual(len(cinemas[0]['showtimes']), 1)
        self.client.get(url)
        self.assertEqual(self.get.call_count, 1)

    def test_identifiant_et_date_invalides(self):
        for url in ('/seances?id=../x', '/seances', '/seances?id=c1&date=demain', '/seances?tmdb_id=x&lat=1&lng=1'):
            self.assertEqual(self.client.get(url).status_code, 400)


class Pannes(Base):
    def test_sans_cle(self):
        with mock.patch.object(api, 'API_KEY', ''):
            r = self.client.get('/seances?id=c1')
        self.assertEqual((r.status_code, r.json['raison']), (503, 'cle_absente'))
        self.get.assert_not_called()

    def test_plafond(self):
        self.get.return_value = reponse([])
        with mock.patch.object(api, 'MAX_PAR_JOUR', 2):
            codes = [self.client.get(f'/seances?id=c{i}').status_code for i in range(4)]
        self.assertEqual(codes, [200, 200, 503, 503])
        self.assertEqual(self.get.call_count, 2)

    def test_pause_apres_un_refus(self):
        self.get.return_value = reponse([], 429, {'Retry-After': '3600'})
        self.assertEqual([self.client.get('/seances?id=c1').status_code for _ in range(3)], [503] * 3)
        self.assertEqual(self.get.call_count, 1)

    def test_ancien_programme_si_la_source_tombe(self):
        self.get.return_value = reponse([seance(AUJ, '20:30')])
        self.client.get('/seances?id=c1')
        self.get.side_effect = requests.ConnectionError()
        with mock.patch.object(api, 'DUREE_PROGRAMME', -1):
            r = self.client.get('/seances?id=c1')
        self.assertEqual((r.status_code, len(r.json['seances'])), (200, 1))


if __name__ == '__main__':
    unittest.main()
