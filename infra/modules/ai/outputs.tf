output "openai_endpoint" {
  description = "Azure OpenAI endpoint (FP_LLM_BASE_URL)."
  value       = azurerm_cognitive_account.openai.endpoint
}

output "content_safety_endpoint" {
  description = "Content Safety endpoint."
  value       = azurerm_cognitive_account.content_safety.endpoint
}

output "search_endpoint" {
  description = "AI Search endpoint."
  value       = "https://${azurerm_search_service.this.name}.search.windows.net"
}
