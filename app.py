import dlt
from dlt.sources.rest_api import RESTAPIConfig, rest_api_resources

@dlt.source
def dvsa_mot_history_source(api_key=dlt.secrets.value):
    config: RESTAPIConfig = {
        "client": {
            "base_url": "https://history.mot.api.gov.uk",
            "auth": {"type": "bearer", "token": api_key},
        },
        "resources": [
            {"name": "mot_tests_all", "endpoint": {"path": "/trade/vehicles/mot-tests?page={page}"}},
            {"name": "mot_tests_by_date", "endpoint": {"path": "/trade/vehicles/mot-tests?date={date}&page={page}"}}
        ],
    }
    yield from rest_api_resources(config)


def get_data() -> None:
    pipeline = dlt.pipeline(
        pipeline_name="dvsa_mot_history_pipeline",
        destination="duckdb",
        dataset_name="dvsa_mot_history_data",
    )
    load_info = pipeline.run(dvsa_mot_history_source())
    print(load_info)