# Deploys OpsVerity to one Docker host: this computer, or a server through docker_host.

terraform {
  required_version = ">= 1.8"
  required_providers {
    docker = {
      source  = "kreuzwerker/docker"
      version = "~> 4.7"
    }
    random = {
      source  = "hashicorp/random"
      version = "~> 3.6"
    }
  }
}

provider "docker" {
  host = var.docker_host
}

locals {
  root     = abspath("${path.module}/..")
  apps_dir = "${local.root}/examples"
  source_files = sort(concat(
    ["Dockerfile", "pyproject.toml", ".streamlit/config.toml"],
    [for f in fileset(local.root, "src/opsverity/**") : f if can(regex("\\.(py|sql)$", f))],
  ))
}

resource "random_password" "database" {
  length  = 32
  special = false
}

resource "random_password" "dashboard" {
  length  = 20
  special = false
}

resource "docker_image" "opsverity" {
  name = "opsverity:local"
  build {
    context = local.root
  }
  triggers = {
    source = sha256(join("", [for f in local.source_files : filesha256("${local.root}/${f}")]))
  }
}

resource "docker_image" "postgres" {
  name         = "pgvector/pgvector:pg17"
  keep_locally = true
}

# Used by the health checks that OpsVerity runs inside the network of each app.
resource "docker_image" "curl" {
  name         = "curlimages/curl:latest"
  keep_locally = true
}

# The dashboard is only on the front network, so it cannot reach the database.
resource "docker_network" "front" {
  name = "opsverity-front"
}

resource "docker_network" "back" {
  name = "opsverity-back"
}

resource "docker_volume" "database" {
  name = "opsverity-deploy-data"
}

resource "docker_container" "database" {
  name    = "opsverity-deploy-db"
  image   = docker_image.postgres.image_id
  restart = "unless-stopped"
  wait    = true
  env = [
    "POSTGRES_USER=opsverity",
    "POSTGRES_DB=opsverity",
    "POSTGRES_PASSWORD=${random_password.database.result}",
  ]
  networks_advanced {
    name    = docker_network.back.name
    aliases = ["db"]
  }
  volumes {
    volume_name    = docker_volume.database.name
    container_path = "/var/lib/postgresql/data"
  }
  healthcheck {
    # -h: the first start runs a temporary server that only listens on a socket.
    test     = ["CMD", "pg_isready", "-h", "127.0.0.1", "-U", "opsverity"]
    interval = "2s"
    retries  = 30
  }
}

resource "docker_container" "api" {
  name         = "opsverity-deploy-api"
  image        = docker_image.opsverity.image_id
  restart      = "unless-stopped"
  wait         = true
  wait_timeout = 120
  read_only    = true
  tmpfs        = { "/tmp" = "" }
  command = concat(
    ["opsverity", "--host", "0.0.0.0"],
    [for app in var.apps : "${local.apps_dir}/${app}/opsverity.yaml"],
  )
  env = concat([
    "HOME=/tmp",
    "OPSVERITY_DATABASE_URL=postgresql://opsverity:${random_password.database.result}@db/opsverity",
    "OPSVERITY_PASSWORD=${random_password.dashboard.result}",
    "OPSVERITY_UI_URL=http://127.0.0.1:${var.dashboard_port}",
  ], var.groq_api_key == "" ? [] : ["GROQ_API_KEY=${var.groq_api_key}"])
  networks_advanced {
    name = docker_network.back.name
  }
  networks_advanced {
    name    = docker_network.front.name
    aliases = ["api"]
  }
  ports {
    internal = 8400
    external = var.api_port
    ip       = "127.0.0.1"
  }
  # Close to root access on the host. No other container gets it.
  volumes {
    host_path      = "/var/run/docker.sock"
    container_path = "/var/run/docker.sock"
  }
  # The same path inside and outside, so Compose gives the same result in both places.
  volumes {
    host_path      = local.apps_dir
    container_path = local.apps_dir
  }
  healthcheck {
    test     = ["CMD", "python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8400/healthz')"]
    interval = "3s"
    timeout  = "5s"
    retries  = 30
  }
  depends_on = [docker_container.database, docker_image.curl]
}

resource "docker_container" "dashboard" {
  name         = "opsverity-deploy-dashboard"
  image        = docker_image.opsverity.image_id
  restart      = "unless-stopped"
  wait         = true
  wait_timeout = 60
  user         = "1000:1000"
  read_only    = true
  tmpfs        = { "/tmp" = "" }
  command      = ["streamlit", "run", "/app/src/opsverity/ui/dashboard.py"]
  env = [
    "HOME=/tmp",
    "OPSVERITY_API_URL=http://api:8400",
    "STREAMLIT_SERVER_ADDRESS=0.0.0.0",
  ]
  capabilities {
    drop = ["ALL"]
  }
  networks_advanced {
    name = docker_network.front.name
  }
  ports {
    internal = 8501
    external = var.dashboard_port
    ip       = "127.0.0.1"
  }
  healthcheck {
    test     = ["CMD", "python", "-c", "import urllib.request as u; u.urlopen('http://127.0.0.1:8501/_stcore/health')"]
    interval = "3s"
    timeout  = "5s"
    retries  = 20
  }
  depends_on = [docker_container.api]
}
