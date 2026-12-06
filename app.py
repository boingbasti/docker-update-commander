from flask import Flask, render_template, jsonify, request
import docker
import socket
import logging
import json
import os
import time
import threading
from datetime import datetime

# Configure logging
logging.basicConfig(level=logging.INFO, format='%(asctime)s - %(name)s - %(levelname)s - %(message)s')
logger = logging.getLogger(__name__)

app = Flask(__name__)

# --- Configuration Setup ---
CONFIG_DIR = "/app/config"
CONFIG_FILE = os.path.join(CONFIG_DIR, "config.json")

os.makedirs(CONFIG_DIR, exist_ok=True)

# Global Cache
SERVER_CACHE = {}
CACHE_LOCK = threading.Lock()

# Default settings
DEFAULT_CONFIG = {
    "check_mode": "manual",       # Options: 'manual', 'startup', 'background'
    "check_interval": 60,         # Minutes
    "auto_update_mode": "off",    # Options: 'off', 'all', 'selected'
    "auto_update_containers": [], # List of container names
    "remove_old_images": False,   # Remove replaced images after update
    "restart_dependents": False   # Restart containers that share network with updated container
}

# Docker Setup
try:
    client = docker.from_env()
except Exception as e:
    logger.error(f"Failed to connect to Docker Socket: {e}")
    client = None

# Release number baked in at build time (see Dockerfile ARG VERSION)
APP_VERSION = os.environ.get("APP_VERSION", "dev")

# Maintained Watchtower fork; the original containrrr/watchtower is unmaintained
UPDATER_IMAGE = "nickfedor/watchtower"
# Check the registry for a newer updater image at most this often; every
# pull counts against Docker Hub rate limits even if nothing is downloaded.
UPDATER_PULL_INTERVAL = 3600  # seconds
UPDATER_LOCK = threading.Lock()
UPDATER_LAST_PULL = 0.0

# --- Helper Functions ---

def load_config():
    """Loads configuration from JSON file or returns defaults."""
    if not os.path.exists(CONFIG_FILE):
        return DEFAULT_CONFIG.copy()
    try:
        with open(CONFIG_FILE, 'r') as f:
            return {**DEFAULT_CONFIG, **json.load(f)}
    except Exception as e:
        logger.error(f"Error loading config: {e}")
        return DEFAULT_CONFIG.copy()

def save_config(config):
    """Saves configuration to JSON file."""
    try:
        with open(CONFIG_FILE, 'w') as f:
            json.dump(config, f, indent=4)
        return True
    except Exception as e:
        logger.error(f"Error saving config: {e}")
        return False

def get_image_name(container):
    """Robustly retrieve the image name."""
    try:
        if container.image.tags:
            return container.image.tags[0]
        image_config = container.attrs.get('Config', {}).get('Image', '')
        if image_config:
            return image_config
        return "unknown-image"
    except Exception as e:
        return "unknown"

# Error fragments the registry/daemon returns when an image genuinely does not
# exist remotely (locally built image, private repo without login, wrong tag).
REGISTRY_MISSING_MARKERS = (
    "manifest unknown",
    "not found",
    "repository does not exist",
    "pull access denied",
    "requested access to the resource is denied",
    "unauthorized",
    "invalid reference format",
)

def is_registry_missing_error(err):
    """Returns True if a pull error means 'image not on registry', False for transient errors."""
    if isinstance(err, docker.errors.NotFound):
        return True
    status = getattr(getattr(err, 'response', None), 'status_code', None)
    if status in (401, 403, 404):
        return True
    message = str(getattr(err, 'explanation', None) or err).lower()
    return any(marker in message for marker in REGISTRY_MISSING_MARKERS)

def perform_single_check(container_id):
    """
    Performs the update check logic for a single container.
    """
    container = client.containers.get(container_id)
    current_img = container.image
    current_id = current_img.id
    
    image_name = get_image_name(container)
    
    if not image_name or image_name == "unknown-image":
        raise ValueError("Could not determine image name")

    current_created = current_img.attrs.get('Created', 'Unknown')
    
    new_id = None
    new_created = None
    update_available = False
    is_local = False

    # Try to pull latest image
    try:
        new_img = client.images.pull(image_name)
        new_id = new_img.id
        new_created = new_img.attrs.get('Created', 'Unknown')
        update_available = new_id != current_id
        
    except docker.errors.APIError as e:
        if not is_registry_missing_error(e):
            # Transient registry/network problem (timeout, rate limit, 5xx, ...):
            # do not misclassify the image as local, report the check as failed.
            logger.warning(f"Registry check for '{image_name}' failed (transient error): {e}")
            raise RuntimeError(f"Registry check failed: {e}") from e

        is_local = True
        logger.info(f"Local detection: '{image_name}' not found on registry. Treating as local image. ({e})")

        # No registry to compare against, but a newer build with the same tag
        # may already sit in the local image cache (e.g. after a manual
        # `docker build` that hasn't been rolled out to the container yet).
        try:
            local_img = client.images.get(image_name)
            new_id = local_img.id
            new_created = local_img.attrs.get('Created', 'Unknown')
            update_available = new_id != current_id
        except docker.errors.ImageNotFound:
            pass
    except Exception as e:
        raise e

    result = {
        'update_available': update_available,
        'is_local': is_local,
        'current_id_short': current_id.split(':')[-1][:12],
        'new_id_short': new_id.split(':')[-1][:12] if new_id else "n/a",
        'current_created': current_created,
        'new_created': new_created if new_created else "n/a",
        'checked_at': datetime.now().isoformat()
    }
    
    with CACHE_LOCK:
        SERVER_CACHE[container_id] = result
        
    return result

def ip_derived_mac(ip):
    """Returns the legacy Docker MAC for an IPv4 address (02:42 + the four IP bytes)."""
    try:
        return "02:42:" + ":".join(f"{int(octet):02x}" for octet in ip.split('.'))
    except (ValueError, AttributeError):
        return None

def capture_pinned_macs(container_name):
    """Collect endpoint MACs that follow the legacy '02:42 + IP' scheme.

    Docker >= 26 only generates random MACs, so a MAC matching this scheme was
    set explicitly (e.g. compose mac_address). Watchtower treats such MACs as
    engine-generated and drops them on recreation, so they must be restored.
    """
    pinned = {}
    try:
        container = client.containers.get(container_name)
        networks = container.attrs.get('NetworkSettings', {}).get('Networks', {}) or {}
        for net_name, endpoint in networks.items():
            mac = (endpoint.get('MacAddress') or '').lower()
            ip = endpoint.get('IPAddress')
            if mac and ip and mac == ip_derived_mac(ip):
                pinned[net_name] = mac
    except Exception as e:
        logger.warning(f"Could not read MAC addresses of '{container_name}': {e}")
    return pinned

def connect_with_endpoint_settings(network, container, endpoint, mac_address=None):
    """Attach a container to a network with its previous endpoint settings.

    Only addresses from IPAMConfig are reused: those were configured explicitly
    (e.g. ipv4_address in compose). Dynamically assigned addresses are rejected
    by Docker on networks without a user-configured subnet. If the full
    configuration fails, fall back to a plain connect so the container is not
    left without network.
    """
    ipam = endpoint.get('IPAMConfig') or {}
    connect_kwargs = {
        'ipv4_address': ipam.get('IPv4Address') or None,
        'ipv6_address': ipam.get('IPv6Address') or None,
        'aliases': endpoint.get('Aliases') or None,
        'driver_opt': endpoint.get('DriverOpts') or None,
        'mac_address': mac_address or None,
    }
    # Degrade step by step: full settings, then without MAC, then defaults only
    attempts = [
        connect_kwargs,
        {**connect_kwargs, 'mac_address': None},
        {'aliases': connect_kwargs['aliases']},
    ]
    for i, kwargs in enumerate(attempts):
        if i > 0 and kwargs == attempts[i - 1]:
            continue
        try:
            network.connect(container, **kwargs)
            return i == 0
        except Exception as e:
            if i == len(attempts) - 1:
                raise
            logger.error(f"Could not attach '{container.name}' to '{network.name}' with {kwargs}: {e} - retrying with fewer settings")

def restore_pinned_macs(container_name, pinned):
    """Reattach networks whose fixed MAC was lost during recreation (requires a short restart)."""
    if not pinned:
        return
    try:
        container = client.containers.get(container_name)
        networks = container.attrs.get('NetworkSettings', {}).get('Networks', {}) or {}
        lost = {
            net_name: mac for net_name, mac in pinned.items()
            if net_name in networks and (networks[net_name].get('MacAddress') or '').lower() != mac
        }
        if not lost:
            return
    except Exception as e:
        logger.error(f"Could not inspect '{container_name}' for MAC restoration: {e}")
        return

    logger.info(f"Restoring fixed MAC address of '{container_name}' on {list(lost)} (container restarts once)")
    try:
        container.stop()
    except Exception as e:
        logger.error(f"Could not stop '{container_name}' for MAC restoration: {e}")
        return

    restored = True
    try:
        for net_name, mac in lost.items():
            try:
                network = client.networks.get(net_name)
                network.disconnect(container, force=True)
                if not connect_with_endpoint_settings(network, container, networks[net_name], mac):
                    restored = False
            except Exception as e:
                restored = False
                logger.error(f"Could not restore MAC address of '{container_name}' on '{net_name}': {e}")
    finally:
        # Never leave the container stopped, even if reattaching failed
        try:
            container.start()
        except Exception as e:
            logger.error(f"Could not start '{container_name}' after MAC restoration: {e}")

    if restored:
        logger.info(f"Restored fixed MAC address of '{container_name}': {lost}")

def ensure_updater_image():
    """Make sure the updater image is available and reasonably fresh.

    Pulls only if the image is missing locally or the last registry check is
    older than UPDATER_PULL_INTERVAL, so a mass update doesn't hit the
    registry once per container. If a newer image arrived, the outdated one
    is cleaned up.
    """
    global UPDATER_LAST_PULL
    with UPDATER_LOCK:
        try:
            previous_id = client.images.get(UPDATER_IMAGE).id
        except docker.errors.ImageNotFound:
            previous_id = None
        except Exception as e:
            logger.warning(f"Could not inspect local updater image: {e}")
            previous_id = None

        if previous_id and (time.time() - UPDATER_LAST_PULL) < UPDATER_PULL_INTERVAL:
            return

        try:
            logger.info(f"Pulling latest updater image: {UPDATER_IMAGE}")
            new_id = client.images.pull(UPDATER_IMAGE).id
            UPDATER_LAST_PULL = time.time()
        except Exception as e:
            logger.warning(f"Could not pull latest updater image, using local cache: {e}")
            return

        if previous_id and new_id != previous_id:
            logger.info(f"Updater image updated ({previous_id.split(':')[-1][:12]} -> {new_id.split(':')[-1][:12]})")
            cleanup_old_updater_images()

def trigger_updater_engine(container_name, old_image_id=None):
    """Triggers the external updater engine (Watchtower)."""

    ensure_updater_image()

    pinned_macs = capture_pinned_macs(container_name)

    client.containers.run(
        image=UPDATER_IMAGE,
        command=f"--run-once {container_name}",
        volumes={'/var/run/docker.sock': {'bind': '/var/run/docker.sock', 'mode': 'rw'}},
        auto_remove=True
    )

    restore_pinned_macs(container_name, pinned_macs)

    # Remove old image if setting is enabled
    remove_old_image_if_enabled(old_image_id, container_name)

def remove_old_image_if_enabled(old_image_id, container_name):
    """Remove the pre-update image if the setting is on and nothing else still uses it."""
    if not old_image_id:
        return
    config = load_config()
    if not config.get('remove_old_images', False):
        return
    try:
        # Check if any RUNNING container still uses the old image — don't break those.
        # Stopped containers referencing it are irrelevant (force=True handles them).
        running_users = [
            c.name for c in client.containers.list()
            if c.image.id == old_image_id
        ]
        if running_users:
            logger.info(f"Skipping removal of old image {old_image_id[:12]}: still used by running containers {running_users}")
        else:
            client.images.remove(old_image_id, force=True)
            logger.info(f"Removed old image {old_image_id[:12]} after update of {container_name}")
    except Exception as e:
        logger.warning(f"Could not remove old image {old_image_id[:12]}: {e}")

def get_dependent_containers(container_id, container_name):
    """Find running containers whose network namespace is shared with the given container."""
    dependents = []
    try:
        for c in client.containers.list():
            if c.id == container_id:
                continue
            network_mode = c.attrs.get('HostConfig', {}).get('NetworkMode', '')
            if network_mode.startswith('container:'):
                ref = network_mode.split('container:', 1)[1]
                # ref can be full id, short id, or name
                if ref == container_name or ref == container_id or container_id.startswith(ref):
                    dependents.append(c)
    except Exception as e:
        logger.warning(f"Could not determine dependent containers: {e}")
    return dependents

def collect_dependents_if_enabled(container_id, container_name):
    """Collect dependent containers BEFORE the update while they are still running."""
    config = load_config()
    if not config.get('restart_dependents', False):
        return []
    return get_dependent_containers(container_id, container_name)

def wait_for_healthy(container_name, timeout=180):
    """Wait until the named container is healthy, mirroring depends_on: condition: service_healthy."""
    logger.info(f"Waiting for '{container_name}' to be healthy before restarting dependents...")
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            matches = client.containers.list(filters={'name': container_name})
            for c in matches:
                if c.name == container_name:
                    c.reload()
                    health = c.attrs.get('State', {}).get('Health', {})
                    if health:
                        if health.get('Status') == 'healthy':
                            logger.info(f"'{container_name}' is healthy, restarting dependents.")
                            return True
                    else:
                        if c.status == 'running':
                            logger.info(f"'{container_name}' is running (no healthcheck), restarting dependents.")
                            return True
                    break
        except Exception as e:
            logger.warning(f"Error checking health of '{container_name}': {e}")
        time.sleep(5)
    logger.warning(f"Timed out waiting for '{container_name}' to become healthy after {timeout}s — restarting dependents anyway.")
    return False

def build_recreate_kwargs(container, name, image, network_mode=None):
    """Build client.containers.run() kwargs that preserve a container's config."""
    config = container.attrs.get('Config', {})
    hc = container.attrs.get('HostConfig', {})

    run_kwargs = {
        'image': image,
        'name': name,
        'detach': True,
        'environment': config.get('Env') or [],
        'labels': config.get('Labels') or {},
    }
    if network_mode:
        run_kwargs['network_mode'] = network_mode
    if hc.get('PortBindings') and not network_mode:
        run_kwargs['ports'] = hc['PortBindings']
    if hc.get('Binds'):
        run_kwargs['volumes'] = hc['Binds']
    if hc.get('CapAdd'):
        run_kwargs['cap_add'] = hc['CapAdd']
    if hc.get('CapDrop'):
        run_kwargs['cap_drop'] = hc['CapDrop']
    if hc.get('Privileged'):
        run_kwargs['privileged'] = hc['Privileged']
    if hc.get('Devices'):
        run_kwargs['devices'] = hc['Devices']
    if hc.get('Sysctls'):
        run_kwargs['sysctls'] = hc['Sysctls']
    if hc.get('Tmpfs'):
        run_kwargs['tmpfs'] = hc['Tmpfs']
    if hc.get('RestartPolicy', {}).get('Name'):
        run_kwargs['restart_policy'] = hc['RestartPolicy']
    if config.get('Entrypoint'):
        run_kwargs['entrypoint'] = config['Entrypoint']
    if config.get('Cmd'):
        run_kwargs['command'] = config['Cmd']
    hc_def = config.get('Healthcheck') or {}
    if hc_def.get('Test') and hc_def['Test'] != ['NONE']:
        run_kwargs['healthcheck'] = {
            'test': hc_def['Test'],
            'interval': hc_def.get('Interval'),
            'timeout': hc_def.get('Timeout'),
            'retries': hc_def.get('Retries'),
            'start_period': hc_def.get('StartPeriod'),
        }
    return run_kwargs

def recreate_with_updated_network(dep_container, updated_container_name):
    """Recreate a container whose NetworkMode references a stale container ID.

    Docker Compose stores network_mode as container:<id>, not container:<name>.
    When the provider is recreated by Watchtower (new ID), Docker can no longer
    join the old namespace. Recreation with the container name instead of ID makes
    all subsequent updates self-healing (start() will suffice from then on).
    """
    dep_name = dep_container.name
    new_network_mode = f"container:{updated_container_name}"
    logger.info(f"Recreating '{dep_name}' with network_mode={new_network_mode}")

    try:
        dep_container.remove(force=True)
    except Exception as e:
        logger.warning(f"Could not remove '{dep_name}' before recreation: {e}")
        return False

    try:
        image = dep_container.attrs.get('Config', {}).get('Image')
        run_kwargs = build_recreate_kwargs(dep_container, dep_name, image, network_mode=new_network_mode)
        client.containers.run(**run_kwargs)
        logger.info(f"Recreated '{dep_name}' successfully — future updates will use start() directly")
        return True
    except Exception as e:
        logger.error(f"Failed to recreate container '{dep_name}': {e}")
        return False

def recreate_with_local_image(container_name):
    """Recreate a container in-place using whatever image its tag currently
    resolves to locally — no registry pull. This is the path for images that
    only exist locally (e.g. custom builds), where Watchtower's pull-first
    approach always fails with 'pull access denied'."""
    container = client.containers.get(container_name)
    image = container.attrs.get('Config', {}).get('Image')
    network_mode = container.attrs.get('HostConfig', {}).get('NetworkMode', '')
    is_container_network = network_mode.startswith('container:')

    # Named networks (e.g. macvlan) can carry a fixed IP that Docker won't
    # reassign automatically — capture it so it survives the recreation.
    networks = container.attrs.get('NetworkSettings', {}).get('Networks', {}) or {}
    fixed_network = None
    fixed_endpoint = None
    fixed_mac = None
    if not is_container_network and network_mode not in ('', 'default', 'bridge'):
        net_info = networks.get(network_mode)
        if net_info:
            fixed_network = network_mode
            fixed_endpoint = net_info
            # Since API 1.44 a fixed MAC (compose mac_address) lives on the
            # network endpoint, not in Config — preserve it like the fixed IP.
            fixed_mac = net_info.get('MacAddress') or None

    try:
        container.remove(force=True)
    except Exception as e:
        logger.error(f"Could not remove '{container_name}' before local recreation: {e}")
        raise

    run_kwargs = build_recreate_kwargs(
        container, container_name, image,
        network_mode=network_mode if is_container_network else None
    )

    if fixed_network:
        # containers.run()/create() with no network kwarg auto-attaches the
        # default bridge network, and Docker refuses to reconnect a container
        # that already has a network attached — so the target network can't
        # simply be added afterwards. Detach the auto-added bridge network
        # first, then attach the real one with the original fixed IP, then
        # start — this is the order dockerd requires.
        run_kwargs.pop('network_mode', None)
        new_container = client.containers.create(**run_kwargs)

        new_container.reload()
        for net_name in list(new_container.attrs.get('NetworkSettings', {}).get('Networks', {}).keys()):
            bridge_net = client.networks.get(net_name)
            bridge_net.disconnect(new_container, force=True)

        network = client.networks.get(fixed_network)
        try:
            connect_with_endpoint_settings(network, new_container, fixed_endpoint, fixed_mac)
        finally:
            # The old container is already gone — always start the new one
            new_container.start()
        new_container.reload()
        endpoint = new_container.attrs.get('NetworkSettings', {}).get('Networks', {}).get(fixed_network, {})
        logger.info(f"Recreated '{container_name}' on network '{fixed_network}' with IP {endpoint.get('IPAddress') or endpoint.get('GlobalIPv6Address')} and MAC {endpoint.get('MacAddress')}")
    else:
        if not is_container_network and network_mode not in ('', 'default', 'bridge'):
            run_kwargs['network_mode'] = network_mode
        client.containers.run(**run_kwargs)
        logger.info(f"Recreated '{container_name}' with current local image for '{image}'")

def restart_collected_dependents(dependents, updated_name):
    """Wait for the updated container to be healthy, then restart dependent containers.

    Dependents were collected before the update, so their NetworkMode always
    references the pre-update provider container ID. A container joined to that
    namespace stays reported as 'running' even after the provider is removed and
    recreated — the joining process doesn't crash, it just loses connectivity —
    so status can't be used to decide whether a dependent still needs fixing.
    Every container here is known to reference the now-stale provider ID by
    construction, so it's always restarted rather than skipped when 'running'.
    """
    if not dependents:
        return []
    wait_for_healthy(updated_name)
    restarted = []
    for dep in dependents:
        dep_name = dep.name
        try:
            # Re-fetch by name — the original object may be stale if the container was
            # recreated by Watchtower during a mass update earlier in the same cycle.
            try:
                fresh = client.containers.get(dep_name)
            except docker.errors.NotFound:
                logger.warning(f"Dependent container '{dep_name}' not found after update, skipping")
                continue

            logger.info(f"Restarting dependent container '{dep_name}' (status: {fresh.status}) to rejoin '{updated_name}'s network")
            try:
                if fresh.status == 'running':
                    fresh.restart()
                else:
                    fresh.start()
                restarted.append(dep_name)
                logger.info(f"Restarted dependent container '{dep_name}' after update of '{updated_name}'")
            except Exception as start_err:
                if 'joining network namespace' in str(start_err) and 'No such container' in str(start_err):
                    # NetworkMode holds the old provider container ID (set by Docker Compose at
                    # creation time). Recreate with the provider name so future updates work too.
                    logger.info(f"'{dep_name}' has a stale network namespace reference — recreating")
                    if recreate_with_updated_network(fresh, updated_name):
                        restarted.append(dep_name)
                else:
                    logger.warning(f"Could not restart dependent container '{dep_name}': {start_err}")
        except Exception as e:
            logger.warning(f"Could not handle dependent container '{dep_name}': {e}")
    return restarted

# --- Background Worker ---

def normalize_repo(name):
    """Strip tag/digest and implicit Docker Hub prefixes from an image reference."""
    repo = name.split('@', 1)[0]
    last = repo.rsplit('/', 1)[-1]
    if ':' in last:
        repo = repo.rsplit(':', 1)[0]
    for prefix in ('docker.io/', 'index.docker.io/'):
        if repo.startswith(prefix):
            repo = repo[len(prefix):]
    if repo.startswith('library/'):
        repo = repo[len('library/'):]
    return repo

def remove_dangling_repo_images(repo, reason):
    """Remove unused dangling images that belong to the given repository (via RepoDigests)."""
    used_ids = {c.attrs.get('Image') for c in client.containers.list(all=True)}
    for img in client.images.list(filters={'dangling': True}):
        if img.id in used_ids:
            continue
        repos = {normalize_repo(d) for d in (img.attrs.get('RepoDigests') or [])}
        if repo not in repos:
            continue
        short_id = img.id.split(':')[-1][:12]
        try:
            client.images.remove(img.id)
            logger.info(f"Removed old image {short_id} ({repo}) {reason}")
        except Exception as e:
            logger.warning(f"Could not remove old image {short_id} ({repo}): {e}")

def cleanup_old_updater_images():
    """Remove outdated updater (Watchtower) images left behind after a newer one was pulled."""
    if not client or not load_config().get('remove_old_images', False):
        return
    try:
        remove_dangling_repo_images(normalize_repo(UPDATER_IMAGE), "replaced by a newer updater image")
    except Exception as e:
        logger.warning(f"Cleanup of old updater images failed: {e}")

def cleanup_own_old_images():
    """Remove dangling images left behind by previous self-updates.

    A self-update replaces this container, so the old-image cleanup after the
    update never runs. On startup, remove unused dangling images of our own
    repository (only when 'remove_old_images' is enabled).
    """
    if not client or not load_config().get('remove_old_images', False):
        return
    try:
        current_hostname = socket.gethostname()
        own = next(
            (c for c in client.containers.list()
             if c.attrs.get('Config', {}).get('Hostname', '') == current_hostname),
            None
        )
        if not own:
            return
        own_repo = normalize_repo(own.attrs.get('Config', {}).get('Image', ''))
        if own_repo:
            remove_dangling_repo_images(own_repo, "left behind by a previous self-update")
    except Exception as e:
        logger.warning(f"Startup cleanup of old self-update images failed: {e}")

def background_worker():
    """
    Runs in a separate thread. Checks config and performs updates if enabled.
    """
    logger.info(f"Docker Update Commander version {APP_VERSION} - background worker started.")
    cleanup_own_old_images()
    cleanup_old_updater_images()
    last_check_time = 0

    while True:
        try:
            config = load_config()
            mode = config.get('check_mode', 'manual')
            
            if mode == 'background':
                interval_minutes = int(config.get('check_interval', 60))
                interval_seconds = interval_minutes * 60
                
                if (time.time() - last_check_time) >= interval_seconds:
                    # Record the start time so the schedule does not drift by the cycle duration
                    last_check_time = time.time()
                    logger.info("Background schedule: Starting check cycle...")
                    
                    try:
                        containers = client.containers.list()
                        current_hostname = socket.gethostname()
                        
                        auto_up_mode = config.get('auto_update_mode', 'off')
                        auto_up_list = config.get('auto_update_containers', [])
                        
                        self_container = None
                        for c in containers:
                            image_name = get_image_name(c)
                            if "watchtower" in image_name: continue
                            if c.attrs.get('Config', {}).get('Hostname', '') == current_hostname:
                                self_container = c
                                continue  # process self last

                            try:
                                result = perform_single_check(c.id)

                                if result['update_available'] and not result.get('is_local', False):
                                    should_update = False
                                    if auto_up_mode == 'all':
                                        should_update = True
                                    elif auto_up_mode == 'selected' and c.name in auto_up_list:
                                        should_update = True

                                    if should_update:
                                        logger.info(f"Auto-Update triggered for {c.name}")
                                        saved_id = c.id
                                        dependents = collect_dependents_if_enabled(saved_id, c.name)
                                        trigger_updater_engine(c.name, c.image.id)
                                        restart_collected_dependents(dependents, c.name)
                                        with CACHE_LOCK:
                                            if saved_id in SERVER_CACHE: del SERVER_CACHE[saved_id]

                            except Exception as inner_e:
                                logger.warning(f"Failed to process {c.name}: {inner_e}")

                        # Handle self last so all other containers update first
                        if self_container:
                            try:
                                result = perform_single_check(self_container.id)
                                if result['update_available'] and not result.get('is_local', False):
                                    should_update = False
                                    if auto_up_mode == 'all':
                                        should_update = True
                                    elif auto_up_mode == 'selected' and self_container.name in auto_up_list:
                                        should_update = True
                                    if should_update:
                                        logger.info(f"Auto-Update triggered for self: {self_container.name}")
                                        saved_self_id = self_container.id
                                        dependents = collect_dependents_if_enabled(saved_self_id, self_container.name)
                                        trigger_updater_engine(self_container.name, self_container.image.id)
                                        restart_collected_dependents(dependents, self_container.name)
                            except Exception as inner_e:
                                logger.warning(f"Failed to process self container: {inner_e}")

                        logger.info("Background cycle finished.")
                        
                    except Exception as e:
                        logger.error(f"Error during container loop: {e}")

            time.sleep(10)
            
        except Exception as outer_e:
            logger.error(f"Critical worker error: {outer_e}")
            time.sleep(60)

worker_thread = threading.Thread(target=background_worker, daemon=True)
worker_thread.start()

# --- Routes ---

@app.route('/')
def index():
    return render_template('index.html', version=APP_VERSION)

@app.route('/api/settings', methods=['GET'])
def get_settings():
    return jsonify(load_config())

@app.route('/api/settings', methods=['POST'])
def update_settings():
    new_settings = request.json
    current_config = load_config()
    allowed_keys = ["check_mode", "check_interval", "auto_update_mode", "auto_update_containers", "remove_old_images", "restart_dependents"]
    for key in allowed_keys:
        if key in new_settings:
            current_config[key] = new_settings[key]
    if save_config(current_config):
        return jsonify({'success': True, 'config': current_config})
    else:
        return jsonify({'error': 'Failed to save config'}), 500

@app.route('/api/containers')
def list_containers():
    if not client: return jsonify({'error': 'Docker socket not connected.'}), 500
    containers = []
    current_hostname = socket.gethostname()

    try:
        all_containers = client.containers.list()
    except Exception as e:
        return jsonify({'error': str(e)}), 500

    for c in all_containers:
        try:
            image_name = get_image_name(c)
            if "watchtower" in image_name: continue
            is_self = c.attrs.get('Config', {}).get('Hostname', '') == current_hostname

            network_mode = c.attrs.get('HostConfig', {}).get('NetworkMode', '')
            depends_on_container = network_mode.split('container:', 1)[1] if network_mode.startswith('container:') else None

            container_data = {
                'id': c.id,
                'name': c.name,
                'image': image_name,
                'status': c.status,
                'short_id': c.short_id,
                'is_self': is_self,
                'depends_on_container': depends_on_container,
                'cached_result': None
            }
            
            with CACHE_LOCK:
                if c.id in SERVER_CACHE:
                    container_data['cached_result'] = SERVER_CACHE[c.id]
            
            containers.append(container_data)
        except Exception as e:
            continue

    return jsonify(containers)

@app.route('/api/check/<container_id>', methods=['POST'])
def check_update(container_id):
    if not client: return jsonify({'error': 'No docker connection'}), 500
    try:
        result = perform_single_check(container_id)
        return jsonify(result)
    except Exception as e:
        logger.error(f"Check failed: {e}")
        return jsonify({'error': str(e)}), 500

@app.route('/api/update/<container_name>', methods=['POST'])
def run_update(container_name):
    if not client: return jsonify({'error': 'No docker connection'}), 500
    try:
        old_image_id = None
        container_id = None
        containers = client.containers.list(filters={'name': container_name})
        for c in containers:
            if c.name == container_name:
                old_image_id = c.image.id
                container_id = c.id
                break

        with CACHE_LOCK:
            cached = SERVER_CACHE.get(container_id, {})
        is_local_update = cached.get('is_local', False)

        dependents = collect_dependents_if_enabled(container_id, container_name) if container_id else []
        if is_local_update:
            # Watchtower always attempts a registry pull first and gives up with
            # "pull access denied" on images that only exist locally — it never
            # falls back to an already-newer local image. Recreate directly instead.
            recreate_with_local_image(container_name)
            remove_old_image_if_enabled(old_image_id, container_name)
        else:
            trigger_updater_engine(container_name, old_image_id)
        restarted = restart_collected_dependents(dependents, container_name)
        return jsonify({'success': True, 'message': f'Update triggered for {container_name}', 'restarted_dependents': restarted})
    except Exception as e:
        return jsonify({'error': str(e)}), 500

if __name__ == '__main__':
    app.run(host='0.0.0.0', port=5000)