# Déploiement automatique sur omen

Un timer systemd vérifie toutes les 2 minutes s'il y a un nouveau commit sur `main`.
`deploy/auto-deploy.sh` ne déploie que si :

1. la CI GitHub est **verte** sur ce commit ;
2. le commit ne touche **pas** à des fichiers système (`Dockerfile*`, `docker-compose*.yml`, `deploy/`, `.github/`, `.dockerignore`).
   Dans ce cas il envoie une notification et attend un déploiement manuel :
   `git pull && docker compose up -d --build`.

Après le déploiement, il attend que l'appli réponde sur `HEALTH_URL`. Sinon il revient à la version précédente
et ne retente pas ce commit (il faut un nouveau commit).

## Installation (une seule fois, sur omen)

```bash
cd ~/<dépôt> && git pull
sudo cp deploy/omen-auto-deploy@.service deploy/omen-auto-deploy@.timer /etc/systemd/system/
sudo systemctl daemon-reload
sudo systemctl enable --now omen-auto-deploy@<dépôt>.timer     # <dépôt> = cinema ou cinepro-api
```

Voir les passages : `journalctl -u omen-auto-deploy@<dépôt> -n 30 --no-pager`
Lancer un passage tout de suite : `sudo systemctl start omen-auto-deploy@<dépôt>.service`

## Notifications (facultatif)

Crée un sujet ntfy (https://ntfy.sh, gratuit) dont le nom est difficile à deviner, puis :

```bash
umask 077; mkdir -p ~/.config/deploy
echo "https://ntfy.sh/<ton-sujet-secret>" > ~/.config/deploy/ntfy-url
```

Installe l'application ntfy sur ton téléphone et abonne-toi au même sujet.
Sans ce fichier, les messages vont seulement dans le journal.
