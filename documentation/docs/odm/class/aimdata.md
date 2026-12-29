??? success "Auto-Generated Documentation"
    This set of documentation is automatically generated from source, and will help ensure any change to functionality will always be documented and available on release.

# AimData

> Calculated AIM values for a hit or event.

| Field | Type | Description | Required | Default |
| :--- | :--- | :--- | :--- | :--- |
| concern | Float | Sum of positive effective annotation weights. | :material-checkbox-marked-outline: Yes | `None` |
| assurance | Float | Sum of negative effective annotation weights. | :material-checkbox-marked-outline: Yes | `None` |
| efficacy | Float | Profile-combined efficacy multiplier. | :material-checkbox-marked-outline: Yes | `None` |
| score | Float | Concern plus assurance, multiplied by efficacy. | :material-checkbox-marked-outline: Yes | `None` |
| ambiguity | Float | Concern-assurance conflict, multiplied by efficacy. | :material-checkbox-marked-outline: Yes | `None` |
| score_tier | Integer | Tier calculated from the score thresholds. | :material-checkbox-marked-outline: Yes | `None` |
| ambiguity_tier | Integer | Tier calculated from the ambiguity thresholds. | :material-checkbox-marked-outline: Yes | `None` |
| calculated_tier | Integer | Higher of the calculated score and ambiguity tiers. | :material-checkbox-marked-outline: Yes | `None` |
| tier | Integer | Effective tier, equal to the calculated tier until overridden. | :material-checkbox-marked-outline: Yes | `None` |
| count | Integer | Number of annotations with an opinion that counted. | :material-checkbox-marked-outline: Yes | `None` |
| profile_hash | Keyword | Fingerprint of the profile used for this calculation. | :material-checkbox-marked-outline: Yes | `None` |
| calculated | Date | Time at which the AIM values were calculated. | :material-checkbox-marked-outline: Yes | `None` |
