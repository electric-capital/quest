import { useEffect, useId, useRef, useState } from 'react'
import { Info } from 'lucide-react'
import '../settings/ServiceCredentialsSection.css'
import './PublicAutoProjectSwitch.css'

/**
 * The "Create public AutoProject" row of the New AutoProject page: the label,
 * an "i" button whose bubble says what public means, and the switch (the
 * admin panels' `svc-cred-toggle`).
 *
 * The bubble shows while the mouse is over the "i" (or the bubble) and after
 * a click, tap or Enter, until the next one, Escape or a press elsewhere.
 * Hovering is read from pointer events, not mouse events: a tap ends its
 * pointer (leave) before the click, while its emulated mouseenter has no
 * leave. The bubble stays in the DOM while hidden, since it describes the
 * switch too.
 */
export function PublicAutoProjectSwitch({
  checked,
  onChange,
  disabled = false,
}: {
  checked: boolean
  onChange: (checked: boolean) => void
  disabled?: boolean
}) {
  const switchId = useId()
  const infoId = useId()
  const infoRef = useRef<HTMLSpanElement>(null)
  const [hovered, setHovered] = useState(false)
  const [pinned, setPinned] = useState(false)
  const open = hovered || pinned

  useEffect(() => {
    if (!open) return
    const close = () => {
      setHovered(false)
      setPinned(false)
    }
    const onPointerDown = (e: Event) => {
      if (!infoRef.current?.contains(e.target as Node)) close()
    }
    const onKeyDown = (e: KeyboardEvent) => {
      if (e.key === 'Escape') close()
    }
    document.addEventListener('pointerdown', onPointerDown)
    document.addEventListener('keydown', onKeyDown)
    return () => {
      document.removeEventListener('pointerdown', onPointerDown)
      document.removeEventListener('keydown', onKeyDown)
    }
  }, [open])

  return (
    <div className="public-autoproject-switch">
      <label htmlFor={switchId} className="public-autoproject-switch-label">
        Create public AutoProject
      </label>
      <span
        ref={infoRef}
        onPointerEnter={() => setHovered(true)}
        onPointerLeave={() => setHovered(false)}
      >
        <button
          type="button"
          className="public-autoproject-switch-info"
          aria-label="About public AutoProjects"
          aria-expanded={open}
          aria-describedby={infoId}
          onClick={() => setPinned((p) => !p)}
        >
          <Info size={15} aria-hidden="true" />
        </button>
        <span id={infoId} className="public-autoproject-switch-bubble" hidden={!open}>
          Updates get internet access from the code sandbox, but no access to your internal data or
          connected services (no email, Slack, memories, or skills). Cannot be changed later.
        </span>
      </span>
      <label className="svc-cred-toggle public-autoproject-switch-toggle">
        <input
          id={switchId}
          type="checkbox"
          role="switch"
          className="svc-cred-toggle-input"
          checked={checked}
          onChange={(e) => onChange(e.target.checked)}
          disabled={disabled}
          aria-describedby={infoId}
        />
        <span className="svc-cred-toggle-track" aria-hidden="true">
          <span className="svc-cred-toggle-knob" />
        </span>
      </label>
    </div>
  )
}
