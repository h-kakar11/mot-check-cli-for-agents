Lets you use AI agents to view cars' MOT History easily.

fast setup:


```
git clone https://github.com/h-kakar11/mot-check-cli-for-agents.git
cd mot-check-cli-for-agents
cat << 'EOF' > .env
MOT_CLIENT_ID=your-client-id
MOT_CLIENT_SECRET=your-client-secret
MOT_API_KEY=your-api-key
MOT_TOKEN_URL=https://login.microsoftonline.com/<tenant-id>/oauth2/v2.0/token
```
then go into the .env file and change client id and client secret and you're done. 

to run yourself: 

```
cd <path/to/where/you/cloned>
py cli.py
```
## verbose:

#!/usr/bin/env python3

cli.py - show the MOT history and details of a UK vehicle.

The data comes from the DVSA MOT History API:
https://documentation.history.mot.api.gov.uk

SETUP
  1. Register for free API access:
     https://documentation.history.mot.api.gov.uk/mot-history-api/register
  2. DVSA emails you a client ID, client secret, API key, scope and token URL.
  3. Put the values in environment variables, or in a file called ".env"
     in the same folder as this script (or in the folder you run it from):

        MOT_CLIENT_ID=your-client-id
        MOT_CLIENT_SECRET=your-client-secret
        MOT_API_KEY=your-api-key
        MOT_TOKEN_URL=https://login.microsoftonline.com/<tenant-id>/oauth2/v2.0/token

     Optional settings:
        MOT_SCOPE      default: https://tapi.dvsa.gov.uk/.default
        MOT_TENANT_ID  use this instead of MOT_TOKEN_URL if you prefer
        MOT_API_BASE   default: https://history.mot.api.gov.uk

USAGE
  python mot_check.py                   ask for registrations, one at a time
  python mot_check.py AB12 CDE          look up a registration (spaces are fine)
  python mot_check.py AB12CDE, XY34ZZZ  look up several (separate with commas)
  python mot_check.py AB12CDE --json    print the raw API response
  python mot_check.py --help            show all options

Needs Python 3.8 or newer. Uses only the Python standard library.
