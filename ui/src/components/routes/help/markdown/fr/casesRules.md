# Corrélation et automatisation

Les règles de corrélation placent ou organisent automatiquement les enregistrements correspondants dans un cas. Ouvrez **Règles** depuis la barre latérale du cas pour créer, examiner, activer, désactiver ou supprimer les règles appartenant à ce cas.

## Créer une règle de corrélation

Une règle contient une requête Lucene de correspondance, un chemin de destination, un ou les deux index pris en charge (**hit** et **event**), ainsi qu'un ou plusieurs **déclencheurs** indiquant quand elle s'exécute. Utilisez la commande de recherche dans la boîte de dialogue pour tester la requête avant de créer la règle.

La destination est un modèle Mustache pour le chemin de l'élément de cas. Par exemple, `alerts/{{howler.analytic}}` crée ou utilise un dossier `alerts` et nomme l'élément correspondant selon son analyse. Les dossiers d'une destination rendue sont créés au besoin. Le tableau des règles affiche la destination, la requête, les index, les déclencheurs, l'auteur, l'expiration et l'état d'activation.

`correlation_rule`

## Configurer les déclencheurs et le déplacement d'éléments

Les règles réutilisent le vocabulaire des déclencheurs d'action : **create** (ingestion), **promote**, **demote**, **add_label** et **remove_label**. Par défaut, une nouvelle règle utilise **create**.

- L'évaluation d'un hit déclenche **promote** ou **demote** selon le niveau d'escalade de l'évaluation; une règle devant s'exécuter pour toute évaluation (par exemple `howler.assessment:*` vers `actioned/{{howler.analytic}}`) doit sélectionner les deux.
- L'évaluation d'une règle fonctionne en mode **ajouter ou déplacer** : si un enregistrement correspondant est déjà dans le cas, il est déplacé vers la destination rendue (même si un analyste l'avait placé manuellement). Sinon, il est ajouté.
- Les déplacements sont à sens unique : un élément qui ne correspond plus reste à son emplacement actuel.
- Si l'élément se trouve déjà à la destination rendue, aucune modification n'est effectuée. Si un autre élément porte déjà le même nom dans le dossier de destination, l'élément déplacé est renommé en `nom (id)`.
- Si plusieurs règles d'un cas correspondent à un même élément, la première règle correspondante dans l'ordre du cas l'emporte.

## Définir la durée de vie de la règle

Les règles sont activées par défaut. Une expiration finie est mesurée en jours à partir de la création de la règle. Choisissez **Sans expiration** pour garder une règle active indéfiniment.

**Démarrer l'expiration après la résolution du cas** est disponible seulement lorsqu'une expiration finie est définie. Lorsqu'elle est activée, le compte à rebours commence à la résolution la plus récente du cas; si le cas n'a jamais été résolu, le délai ne commence pas. Désactivez une règle pour interrompre les correspondances sans supprimer sa configuration.

## Rattraper les correspondances historiques

La création d'une règle n'ajoute pas automatiquement les enregistrements historiques. Pour l'appliquer aux éléments de preuve existants :

1. Activez la règle, puis sélectionnez sa commande **Rattraper les alertes**, représentée par une icône d'historique dans le tableau des règles.
2. Choisissez **Alertes depuis**. La limite initiale correspond à 30 jours auparavant; Howler recherche dans les index `hit` et/ou `event` configurés pour la règle les correspondances accessibles dont le champ `timestamp` est égal ou postérieur à cette limite. Ce filtre n'utilise ni `event.created` ni l'heure d'ingestion.
3. Sélectionnez **Aperçu des correspondances** et examinez le compte. Une modification de la limite exige un nouvel aperçu.
4. S'il y a des correspondances, sélectionnez **Soumettre à la corrélation** pour les placer en file d'attente pour un traitement en arrière-plan avec le modèle de destination de cette règle.

Le rattrapage exige une règle activée, mais peut exécuter explicitement une règle dont l'expiration normale est passée ou dont les déclencheurs n'incluent pas `create`. Le compte de l'aperçu inclut toutes les correspondances accessibles, y compris les enregistrements déjà attachés au cas. Le rattrapage utilise le même comportement d'ajout ou de déplacement que les déclencheurs en direct : les enregistrements déjà présents dans le cas sont déplacés vers la destination rendue s'ils ne s'y trouvent pas déjà, les éléments déjà à destination restent inchangés, et les mises à jour du cas peuvent apparaître après la fin du traitement en arrière-plan.

## Automatiser une recherche existante

L'action **Ajouter au cas** est offerte aux utilisateurs autorisés pour l'automatisation. Elle exécute une requête de hit pour le cas sélectionné et utilise une destination Mustache telle que `related/{{howler.analytic}} ({{howler.id}})`. Cette action est utile pour ajouter un groupe existant d'alertes correspondantes et les organiser dans des dossiers générés, tandis que les règles de corrélation traitent les enregistrements au moment de leur ingestion ou par rattrapage explicite.

Cette opération d'automatisation récupère au plus **1 000 hits correspondants par exécution**; un ensemble plus grand n'est pas ajouté au complet. Limitez la requête à des lots distincts ou utilisez le rattrapage d'une règle, qui parcourt les correspondances historiques par pages et prend en charge les index hit et event.
