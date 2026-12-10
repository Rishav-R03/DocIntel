"""Create the local (moto) S3 bucket and SQS queues that Terraform creates in AWS.

Idempotent in the converging sense: re-running applies the current settings to existing queues.
"""

import asyncio
import json
import os
from typing import Any

import aioboto3
from botocore.exceptions import ClientError

ENDPOINT = os.environ["DOCINTEL_AWS_ENDPOINT_URL"]
REGION = os.environ.get("DOCINTEL_AWS_REGION", "us-east-1")
BUCKET = os.environ["DOCINTEL_S3_BUCKET"]
# queue name -> max receives before the DLQ (mirrors infra/envs/dev/main.tf)
QUEUES = {
    os.environ[name].rsplit("/", 1)[-1]: max_receives
    for name, max_receives in (("DOCINTEL_SQS_JOBS_URL", 3), ("DOCINTEL_SQS_AUDIT_REPLAY_URL", 20))
    if os.environ.get(name)
}


async def _queue_with_dlq(sqs: Any, name: str, max_receives: int) -> None:
    """Mirrors infra/modules/queue: 180 s visibility, then the DLQ after `max_receives`."""
    dlq = await sqs.create_queue(QueueName=f"{name}-dlq")
    dlq_attrs = await sqs.get_queue_attributes(
        QueueUrl=dlq["QueueUrl"], AttributeNames=["QueueArn"]
    )
    redrive = {
        "deadLetterTargetArn": dlq_attrs["Attributes"]["QueueArn"],
        "maxReceiveCount": max_receives,
    }
    attributes = {"VisibilityTimeout": "180", "RedrivePolicy": json.dumps(redrive)}
    try:
        await sqs.create_queue(QueueName=name, Attributes=attributes)
    except ClientError as exc:
        if exc.response.get("Error", {}).get("Code") not in (
            "QueueAlreadyExists",
            "QueueNameExists",
        ):
            raise
        # Converge, like Terraform's in-place update: same name, changed settings
        # (e.g. maxReceiveCount 3 -> 20) must update the queue, not fail the bootstrap.
        url = (await sqs.get_queue_url(QueueName=name))["QueueUrl"]
        await sqs.set_queue_attributes(QueueUrl=url, Attributes=attributes)


async def main() -> None:
    session = aioboto3.Session(region_name=REGION)
    async with (
        session.client("s3", endpoint_url=ENDPOINT) as s3,
        session.client("sqs", endpoint_url=ENDPOINT) as sqs,
    ):
        await s3.create_bucket(Bucket=BUCKET)
        for name, max_receives in QUEUES.items():
            await _queue_with_dlq(sqs, name, max_receives)
    print(f"bootstrapped bucket={BUCKET} queues={QUEUES}")


if __name__ == "__main__":
    asyncio.run(main())
