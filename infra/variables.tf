variable "docker_host" {
  description = "The Docker host to deploy to. The project folder must exist there at the same path."
  type        = string
  default     = "unix:///var/run/docker.sock"
}

variable "apps" {
  description = "Folders in examples/ to watch"
  type        = list(string)
  default     = ["miniflux"]
}

variable "groq_api_key" {
  description = "Optional. Without it, OpsVerity uses rules only. Set it with TF_VAR_groq_api_key."
  type        = string
  default     = ""
  sensitive   = true
}

variable "dashboard_port" {
  type    = number
  default = 8501
}

variable "api_port" {
  type    = number
  default = 8400
}
