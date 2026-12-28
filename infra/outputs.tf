output "dashboard" {
  value = "http://127.0.0.1:${var.dashboard_port}"
}

output "password" {
  value     = random_password.dashboard.result
  sensitive = true
}
