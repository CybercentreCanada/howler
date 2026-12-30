??? success "Auto-Generated Documentation"
    This set of documentation is automatically generated from source, and will help ensure any change to functionality will always be documented and available on release.

# AimData

> Calculated AIM values for a hit or event.

| Field | Type | Description | Required | Default |
| :--- | :--- | :--- | :--- | :--- |
| concern | Float | Sum of positive effective annotation weights. | :material-minus-box-outline: Optional | `None` |
| assurance | Float | Sum of negative effective annotation weights. | :material-minus-box-outline: Optional | `None` |
| efficacy | Float | Profile-combined efficacy multiplier. | :material-minus-box-outline: Optional | `None` |
| score | Float | Concern plus assurance, multiplied by efficacy. | :material-minus-box-outline: Optional | `None` |
| ambiguity | Float | Concern-assurance conflict, multiplied by efficacy. | :material-minus-box-outline: Optional | `None` |
| score_tier | Integer | Tier calculated from the score thresholds. | :material-minus-box-outline: Optional | `None` |
| ambiguity_tier | Integer | Tier calculated from the ambiguity thresholds. | :material-minus-box-outline: Optional | `None` |
| calculated_tier | Integer | Higher of the calculated score and ambiguity tiers. | :material-minus-box-outline: Optional | `None` |
| tier_override | Integer | Analyst-set tier that takes precedence over the calculated tier. | :material-minus-box-outline: Optional | `None` |
| tier_override_reason | Text | Reason provided by the analyst for the tier override. | :material-minus-box-outline: Optional | `None` |
| tier | Integer | Effective tier, equal to the calculated tier until overridden. | :material-minus-box-outline: Optional | `None` |
| count | Integer | Number of annotations with an opinion that counted. | :material-minus-box-outline: Optional | `None` |
| profile_hash | Keyword | Fingerprint of the profile used for this calculation. | :material-minus-box-outline: Optional | `None` |
| calculated | Date | Time at which the AIM values were calculated. | :material-minus-box-outline: Optional | `None` |
