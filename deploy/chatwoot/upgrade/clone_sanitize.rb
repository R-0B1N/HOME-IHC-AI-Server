# Runs ONLY inside the rehearsal clone (aborts otherwise). Neutralises everything that could
# call out: webhooks, agent bots, automations, campaigns, integration hooks, API-channel
# webhooks, and replaces WhatsApp provider API keys with a dummy. The clone network is also
# internal-only, so this is the second layer, not the only one.
host = ActiveRecord::Base.connection_db_config.configuration_hash[:host].to_s
abort "NOT THE CLONE (db host #{host})" unless host == 'cwclone-pg'

def safe(label)
  puts "sanitize #{label}=#{yield}"
rescue StandardError => e
  puts "sanitize #{label}=skipped (#{e.class})"
end

safe('webhooks_deleted') { Webhook.delete_all }
safe('agent_bot_inboxes_deleted') { AgentBotInbox.delete_all }
safe('agent_bot_urls_cleared') { AgentBot.where.not(outgoing_url: [nil, '']).update_all(outgoing_url: nil) }
safe('automation_rules_disabled') { AutomationRule.where(active: true).update_all(active: false) }
safe('campaigns_completed') { Campaign.where(campaign_status: :active).update_all(campaign_status: Campaign.campaign_statuses[:completed]) }
safe('integration_hooks_disabled') { Integrations::Hook.update_all(status: Integrations::Hook.statuses[:disabled]) }
safe('api_channel_webhooks_cleared') { Channel::Api.where.not(webhook_url: [nil, '']).update_all(webhook_url: nil) }
safe('whatsapp_provider_credentials_replaced') do
  n = 0
  Channel::Whatsapp.find_each do |c|
    cfg = (c.provider_config || {}).to_h
    cfg['api_key'] = 'clone-stub-not-a-token'
    c.update_columns(provider_config: cfg) # rubocop:disable Rails/SkipsModelValidations
    n += 1
  end
  n
end
safe('remaining_webhooks') { Webhook.count }
safe('remaining_active_automations') { AutomationRule.where(active: true).count }
safe('remaining_agent_bot_inboxes') { AgentBotInbox.count }
