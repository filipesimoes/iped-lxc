import asyncio
import json
import logging
import uuid
from typing import Optional
from fastapi import APIRouter, HTTPException, WebSocket, WebSocketDisconnect, status, Query
from sse_starlette.sse import EventSourceResponse
import redis.asyncio as aioredis
from app.config import settings
from app.schemas import InstanceStart, JobStatusResponse
from app.redis_state import (
    acquire_vmid_provisioning_job,
    delete_job_status,
    delete_session,
    get_job_status,
    get_session,
    release_vmid_provisioning_job,
    set_job_status,
)
from app.tasks import provision_container_task, destroy_container_task

logger = logging.getLogger(__name__)

router = APIRouter()


@router.post("/instances/start", response_model=JobStatusResponse, status_code=status.HTTP_202_ACCEPTED, summary="Start an IPED instance")
async def start_instance(payload: InstanceStart):
    """
    Starts a pre-configured IPED container instance.
    Starts an asynchronous provisioning Celery task.
    Returns a Job ID immediately, deduplicating concurrent requests for the same VMID
    while a provisioning job is already Pending or Starting.
    """
    for _ in range(2):
        job_id = str(uuid.uuid4())
        # Save initial status before acquiring lock so concurrent callers never read a missing job
        set_job_status(job_id, "Pending", vmid=payload.vmid)

        existing_job_id = acquire_vmid_provisioning_job(payload.vmid, job_id)
        if existing_job_id is None:
            logger.info(f"Received request to start container with VMID: {payload.vmid}. Generated job_id: {job_id}")
            try:
                # Spawn Celery Task
                provision_container_task.delay(
                    job_id,
                    payload.vmid,
                    payload.proxmox_node,
                    payload.proxmox_bridge,
                    payload.iped_api_key
                )
            except Exception as exc:
                release_vmid_provisioning_job(payload.vmid, job_id)
                set_job_status(
                    job_id,
                    "Failed",
                    error=f"Failed to enqueue provisioning task: {exc}",
                    vmid=payload.vmid,
                )
                raise

            return JobStatusResponse(
                job_id=job_id,
                status="Pending",
                vmid=payload.vmid,
            )

        # Lost the lock race — discard unused job entry
        delete_job_status(job_id)
        existing_job = get_job_status(existing_job_id)
        if existing_job and existing_job.get("status") in ("Pending", "Starting"):
            logger.info(
                f"Deduplicated start request for VMID {payload.vmid}: "
                f"reusing active job_id={existing_job_id} (status={existing_job.get('status')})"
            )
            existing_job.pop("lxc_ip", None)
            return JobStatusResponse(**existing_job)

        # Stale lock (job missing or already terminal) — clean up and retry once
        release_vmid_provisioning_job(payload.vmid, existing_job_id)

    raise HTTPException(
        status_code=status.HTTP_409_CONFLICT,
        detail=f"Provisioning lock contention for VMID {payload.vmid}. Please retry.",
    )



@router.get("/jobs/{job_id}", response_model=JobStatusResponse)
async def get_job(job_id: str):
    """
    Returns the current status of the provisioning job.
    """
    job = get_job_status(job_id)
    if not job:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail=f"Provisioning job with ID {job_id} not found."
        )
    job.pop("lxc_ip", None)
    return JobStatusResponse(**job)


@router.delete("/instances/{token}", status_code=status.HTTP_200_OK, summary="Stop an IPED instance")
async def stop_instance(token: str):
    """
    Manually stops the running IPED container instance.
    """
    session = get_session(token)
    if not session:
        raise HTTPException(
            status_code=status.HTTP_404_NOT_FOUND,
            detail="Session not found or already expired."
        )
        
    vmid = session.get("vmid")
    node = session.get("node")
    
    logger.info(f"Manual stop request for token {token}. VMID: {vmid}, Node: {node}")
    
    # Delete session from Redis and check if it is the last active session
    is_last = delete_session(token)
    
    if is_last:
        # Trigger stop task in background
        destroy_container_task.delay(vmid, node)
        return {"status": "stopped", "message": f"Stop triggered for container VMID {vmid}."}
    else:
        logger.info(f"Session {token} removed, but VMID {vmid} has other active sessions. Container remains running.")
        return {"status": "session_removed", "message": f"Session removed. Container VMID {vmid} remains running for other active users."}



@router.websocket("/jobs/{job_id}/ws")
async def job_status_websocket(
    websocket: WebSocket,
    job_id: str,
    api_key: Optional[str] = Query(None, description="The API Key required to authenticate WebSocket connection")
):
    """
    WebSocket endpoint that streams real-time provisioning updates from Redis Pub/Sub.
    """
    # 1. Authenticate WebSocket connection manually
    if api_key != settings.API_KEY:
        await websocket.accept()
        await websocket.close(code=status.WS_1008_POLICY_VIOLATION)
        logger.warning(f"WebSocket connection rejected for job {job_id}: Invalid or missing API Key.")
        return

    await websocket.accept()
    logger.info(f"WebSocket client connected for job: {job_id}")
    
    # Initialize async Redis connection
    redis_conn = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
    pubsub = redis_conn.pubsub()
    channel = f"job_channel:{job_id}"
    await pubsub.subscribe(channel)
    
    # Check current status first to prevent race condition where client connects
    # after the task has already made progress or finished.
    current_status = get_job_status(job_id)
    if current_status:
        current_status.pop("lxc_ip", None)
        current_status.pop("token", None)
        current_status.pop("proxy_url", None)
        await websocket.send_json(current_status)
        if current_status.get("status") in ["Ready", "Failed"]:
            await pubsub.unsubscribe(channel)
            await pubsub.close()
            await redis_conn.close()
            await websocket.close()
            return
            
    try:
        while True:
            # Check for messages on the channel (with 1s timeout to allow loop evaluation)
            message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
            if message:
                data = json.loads(message["data"])
                data.pop("lxc_ip", None)
                data.pop("token", None)
                data.pop("proxy_url", None)
                await websocket.send_json(data)
                if data.get("status") in ["Ready", "Failed"]:
                    break
            await asyncio.sleep(0.1)
    except WebSocketDisconnect:
        logger.info(f"WebSocket client disconnected for job: {job_id}")
    except Exception as e:
        logger.error(f"Error in WebSocket status stream for job {job_id}: {e}")
    finally:
        await pubsub.unsubscribe(channel)
        await pubsub.close()
        await redis_conn.close()
        try:
            await websocket.close()
        except RuntimeError:
            # WebSocket might be already closed
            pass


@router.get("/jobs/{job_id}/sse")
async def job_status_sse(job_id: str):
    """
    SSE endpoint that streams real-time provisioning updates from Redis Pub/Sub.
    """
    async def event_generator():
        redis_conn = aioredis.from_url(settings.REDIS_URL, decode_responses=True)
        pubsub = redis_conn.pubsub()
        channel = f"job_channel:{job_id}"
        await pubsub.subscribe(channel)
        
        # Check current status first
        current_status = get_job_status(job_id)
        if current_status:
            current_status.pop("lxc_ip", None)
            current_status.pop("token", None)
            current_status.pop("proxy_url", None)
            yield {
                "event": "status",
                "data": json.dumps(current_status)
            }
            if current_status.get("status") in ["Ready", "Failed"]:
                await pubsub.unsubscribe(channel)
                await pubsub.close()
                await redis_conn.close()
                return
                
        try:
            while True:
                message = await pubsub.get_message(ignore_subscribe_messages=True, timeout=1.0)
                if message:
                    data = json.loads(message["data"])
                    data.pop("lxc_ip", None)
                    data.pop("token", None)
                    data.pop("proxy_url", None)
                    yield {
                        "event": "status",
                        "data": json.dumps(data)
                    }
                    if data.get("status") in ["Ready", "Failed"]:
                        break
                await asyncio.sleep(0.1)
        except asyncio.CancelledError:
            logger.info(f"SSE client disconnected for job: {job_id}")
        finally:
            await pubsub.unsubscribe(channel)
            await pubsub.close()
            await redis_conn.close()
            
    return EventSourceResponse(event_generator())
