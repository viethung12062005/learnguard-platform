"""Enum subset used by deploy/ml/data_simulator.py in the standalone image.

Keep values and ordering aligned with the Data-ML-MLOPS data.schema module.
The real ML image continues to use its installed schema and ingestion code.
"""

CODE_PRESENTATIONS = ("2013B", "2013J", "2014B", "2014J")
REGIONS = (
    "Scotland", "East Anglian Region", "London Region", "South Region",
    "North Western Region", "West Midlands Region", "South West Region",
    "East Midlands Region", "South East Region", "Wales", "Yorkshire Region",
    "North Region", "Ireland",
)
HIGHEST_EDUCATION = (
    "A Level or Equivalent", "Lower Than A Level", "HE Qualification",
    "No Formal quals", "Post Graduate Qualification",
)
IMD_BANDS = (
    "0-10%", "10-20", "20-30%", "30-40%", "40-50%",
    "50-60%", "60-70%", "70-80%", "80-90%", "90-100%",
)
AGE_BANDS = ("0-35", "35-55", "55<=")
ACTIVITY_TYPES = (
    "resource", "subpage", "oucontent", "url", "forumng", "quiz", "page",
    "oucollaborate", "questionnaire", "ouwiki", "dataplus", "externalquiz",
    "homepage", "glossary", "ouelluminate", "dualpane", "repeatactivity",
    "htmlactivity", "sharedsubpage", "folder",
)
