import { defaultUrlTransform, type Components } from 'react-markdown';
import { RichMarkdown } from './RichMarkdown';
import './EmailBodyPreview.css';

function emailPreviewUrlTransform(url: string): string {
  if (url.trim().toLowerCase().startsWith('cid:')) {
    return url.trim();
  }
  return defaultUrlTransform(url);
}

/**
 * Custom ReactMarkdown components for email body previews on action-request
 * approval cards.
 *
 * Enforces the same no-remote-images policy as ``sanitize_email_html()`` on
 * the backend: remote ``<img>`` tags never issue a network request from the
 * card (preventing prompt-injected exfiltration pixels on preview). Inline
 * ``cid:`` references render as a lightweight badge showing the attachment
 * token or alt text.
 */
const EMAIL_PREVIEW_COMPONENTS: Components = {
  img({ src, alt }) {
    const rawSrc = typeof src === 'string' ? src.trim() : '';
    if (rawSrc.toLowerCase().startsWith('cid:')) {
      const token = rawSrc.slice(4);
      const label = alt?.trim() || token || 'inline image';
      return <span className="email-body-cid-badge">[Inline image: {label}]</span>;
    }
    return alt ? <span>{alt}</span> : null;
  },
  a({ href, children }) {
    if (!href || href.toLowerCase().startsWith('cid:')) {
      return <span>{children}</span>;
    }
    return (
      <a href={href} target="_blank" rel="noopener noreferrer">
        {children}
      </a>
    );
  },
};

interface EmailBodyPreviewProps {
  markdown: string;
}

export function EmailBodyPreview({ markdown }: EmailBodyPreviewProps) {
  return (
    <div className="email-body-preview">
      <RichMarkdown
        components={EMAIL_PREVIEW_COMPONENTS}
        highlight={false}
        urlTransform={emailPreviewUrlTransform}
      >
        {markdown}
      </RichMarkdown>
    </div>
  );
}
