"""Fetch Garmin Connect data through the Personal API and return it as the workflow result."""

import logging
import os
from datetime import date, timedelta

from pydantic import BaseModel, Field

import mistralai.workflows as workflows

logger = logging.getLogger("worker.garmin_sync")


class GarminSyncInput(BaseModel):
    """Input for one sync run."""

    days_back: int = Field(
        default=2,
        ge=1,
        le=30,
        description="How many days back to fetch, counting from today (UTC).",
    )


def _fetch_impl(days_back: int) -> dict:
    from garmin_personal_api import GarminPersonalApiClient, PersonalApiAuthenticator

    api_key = os.environ.get("GARMIN_PERSONAL_API_KEY", "").strip()
    if not api_key:
        raise RuntimeError(
            "Bind a Garmin Personal API key to GARMIN_PERSONAL_API_KEY "
            "(workspace secret bound to the deployment)."
        )

    start = date.today() - timedelta(days=days_back)
    end = date.today()

    with PersonalApiAuthenticator() as authenticator:
        token = authenticator.obtain_token(api_key)

    with GarminPersonalApiClient(token.access_token) as client:
        activities = client.search_activities(
            start_date=start.isoformat(),
            end_date=end.isoformat(),
            limit=50,
        )
        daily_summaries = client.get_daily_summaries(start.isoformat(), end.isoformat())
        sleep_summaries = client.get_daily_sleep_summaries(
            start.isoformat(), end.isoformat()
        )
        daily_heart_rate = {
            day.isoformat(): client.get_daily_heart_rate(day.isoformat())
            for day in _daterange(start, end)
        }

        # Per-activity detail: full activity record and structured workout steps.
        # Failures for a single activity must not break the whole sync.
        activity_details = {}
        activity_workouts = {}
        for activity in activities or []:
            activity_id = activity.get("activityId") or activity.get("activity_id")
            if not activity_id:
                continue
            try:
                activity_details[str(activity_id)] = client.get_activity(activity_id)
            except Exception:
                logger.exception("get_activity failed for %s", activity_id)
            try:
                activity_workouts[str(activity_id)] = client.get_activity_workouts(
                    activity_id
                )
            except Exception:
                logger.exception("get_activity_workouts failed for %s", activity_id)

        # Extra daily health signals (best effort per day).
        daily_hrv = {}
        daily_fitness_age = {}
        daily_spo2 = {}
        for day in _daterange(start, end):
            try:
                daily_hrv[day.isoformat()] = client.get_daily_hrv(day.isoformat())
            except Exception:
                logger.exception("get_daily_hrv failed for %s", day.isoformat())
            try:
                daily_fitness_age[day.isoformat()] = client.get_fitness_age(day.isoformat())
            except Exception:
                logger.exception("get_fitness_age failed for %s", day.isoformat())
            try:
                daily_spo2[day.isoformat()] = client.get_daily_spo2(day.isoformat())
            except Exception:
                logger.exception("get_daily_spo2 failed for %s", day.isoformat())

        # Range-based metrics: VO2 max over the whole window, HR zones once.
        try:
            daily_vo2_max = client.get_daily_vo2_max(
                start.isoformat(), end.isoformat()
            )
        except Exception:
            logger.exception("get_daily_vo2_max failed")
            daily_vo2_max = {}
        try:
            heart_rate_zones = client.get_heart_rate_zones()
        except Exception:
            logger.exception("get_heart_rate_zones failed")
            heart_rate_zones = {}

    return {
        "fetched_at": date.today().isoformat(),
        "range": {"start": start.isoformat(), "end": end.isoformat()},
        "activities": activities,
        "activity_details": activity_details,
        "activity_workouts": activity_workouts,
        "daily_summaries": daily_summaries,
        "sleep_summaries": sleep_summaries,
        "daily_heart_rate": daily_heart_rate,
        "daily_hrv": daily_hrv,
        "daily_fitness_age": daily_fitness_age,
        "daily_spo2": daily_spo2,
        "daily_vo2_max": daily_vo2_max,
        "heart_rate_zones": heart_rate_zones,
    }


def _daterange(start: date, end: date):
    day = start
    while day <= end:
        yield day
        day += timedelta(days=1)


try:
    @workflows.activity(
        name="fetch-garmin-data",
        start_to_close_timeout=timedelta(minutes=10),
        retry_policy_max_attempts=3,
    )
    async def fetch_garmin_data(days_back: int) -> dict:
        """Fetch runs/activities and daily summaries for the last days_back days."""
        return _fetch_impl(days_back)
except Exception:
    logger.exception("ACTIVITY DECORATOR FAILED")
    raise

try:
    @workflows.workflow.define(
        name="garmin-sync",
    )
    class GarminSyncWorkflow:
        @workflows.workflow.entrypoint
        async def run(self, input: GarminSyncInput) -> dict:
            return await fetch_garmin_data(input.days_back)
except Exception:
    logger.exception("WORKFLOW DECORATOR FAILED")
    raise
