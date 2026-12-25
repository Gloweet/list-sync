<template>
  <Card class="glass-card border border-purple-500/30 hover:border-purple-400/50 transition-all duration-300">
    <div class="space-y-4">
      <!-- Header -->
      <div class="flex items-center justify-between">
        <div class="flex items-center gap-2.5">
          <div class="p-2 rounded-lg bg-gradient-to-br from-purple-600/20 to-purple-500/10 border border-purple-500/30">
            <MailIcon class="w-4 h-4 text-purple-400" />
          </div>
          <div>
            <h3 class="text-base font-bold titillium-web-semibold">
              Email (SMTP)
            </h3>
            <p class="text-[10px] text-muted-foreground font-medium">
              Send per-list digests when books are fetched or become available
            </p>
          </div>
        </div>

        <Button
          variant="secondary"
          size="sm"
          @click="$emit('test-email')"
        >
          <SendIcon class="w-4 h-4 mr-2" />
          Send Test
        </Button>
      </div>

      <!-- SMTP Enabled Toggle -->
      <div>
        <div class="flex items-center gap-3">
          <span
            :class="[
              'text-sm font-semibold tabular-nums',
              localValue.enabled ? 'text-green-400' : 'text-gray-400'
            ]"
          >
            {{ localValue.enabled ? 'ON' : 'OFF' }}
          </span>
          <button
            type="button"
            role="switch"
            :aria-checked="localValue.enabled"
            :class="[
              'relative inline-flex h-7 w-14 items-center rounded-full transition-all duration-200 focus:outline-none focus:ring-2 focus:ring-primary focus:ring-offset-2 focus:ring-offset-black',
              localValue.enabled ? 'bg-green-500' : 'bg-gray-600'
            ]"
            @click="toggleEnabled"
          >
            <span
              :class="[
                'inline-flex items-center justify-center h-6 w-6 transform rounded-full bg-white shadow-lg transition-all duration-200',
                localValue.enabled ? 'translate-x-7' : 'translate-x-0.5'
              ]"
            >
              <CheckIcon v-if="localValue.enabled" :size="14" class="text-green-500" />
              <XIcon v-else :size="14" class="text-gray-600" />
            </span>
          </button>
          <span class="text-sm text-muted-foreground">
            {{ localValue.enabled ? 'Enabled' : 'Disabled' }}
          </span>
        </div>
      </div>

      <!-- Form Fields -->
      <div class="grid grid-cols-1 sm:grid-cols-3 gap-4">
        <div class="sm:col-span-2">
          <label class="block text-xs font-semibold mb-2 text-foreground">SMTP Host</label>
          <Input
            v-model="localValue.host"
            type="text"
            placeholder="smtp.gmail.com"
            @update:model-value="emitUpdate"
          />
        </div>
        <div>
          <label class="block text-xs font-semibold mb-2 text-foreground">Port</label>
          <Input
            :model-value="localValue.port"
            type="number"
            placeholder="587"
            @update:model-value="onPortInput"
          />
        </div>
      </div>

      <div>
        <label class="block text-xs font-semibold mb-2 text-foreground">Username</label>
        <Input
          v-model="localValue.username"
          type="email"
          placeholder="you@gmail.com"
          autocomplete="username"
          @update:model-value="emitUpdate"
        />
      </div>

      <div>
        <label class="block text-xs font-semibold mb-2 text-foreground">Password / App Password</label>
        <Input
          v-model="localValue.password"
          type="password"
          revealable
          placeholder="Gmail App Password"
          autocomplete="new-password"
          @update:model-value="emitUpdate"
        />
        <p class="text-xs text-muted-foreground mt-1.5">
          For Gmail, create an App Password (2-step verification required) — your regular password won't work.
        </p>
      </div>

      <div>
        <label class="block text-xs font-semibold mb-2 text-foreground">From Address <span class="text-muted-foreground">(optional)</span></label>
        <Input
          v-model="localValue.fromEmail"
          type="email"
          placeholder="Defaults to the username"
          @update:model-value="emitUpdate"
        />
      </div>

      <div>
        <label class="block text-xs font-semibold mb-2 text-foreground">Test Recipient</label>
        <Input
          v-model="localValue.testRecipient"
          type="email"
          placeholder="you@gmail.com"
          @update:model-value="emitUpdate"
        />
        <p class="text-xs text-muted-foreground mt-1.5">
          Used by "Send Test" only. Per-list recipients are set in each list's details.
        </p>
      </div>
    </div>
  </Card>
</template>

<script setup lang="ts">
import {
  Mail as MailIcon,
  Send as SendIcon,
  Check as CheckIcon,
  X as XIcon,
} from 'lucide-vue-next'

interface EmailSettings {
  enabled: boolean
  host: string
  port: number
  username: string
  password: string
  fromEmail: string
  testRecipient: string
}

interface Props {
  modelValue: EmailSettings
}

const props = defineProps<Props>()

const emit = defineEmits<{
  'update:modelValue': [value: EmailSettings]
  'test-email': []
}>()

const localValue = ref({ ...props.modelValue })

watch(
  () => props.modelValue,
  (newValue) => {
    localValue.value = { ...newValue }
  },
  { deep: true }
)

const emitUpdate = () => {
  emit('update:modelValue', { ...localValue.value })
}

const onPortInput = (value: string | number) => {
  const parsed = parseInt(String(value), 10)
  localValue.value.port = Number.isNaN(parsed) ? 587 : parsed
  emitUpdate()
}

const toggleEnabled = () => {
  localValue.value.enabled = !localValue.value.enabled
  emitUpdate()
}
</script>
