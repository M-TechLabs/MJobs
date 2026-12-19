import React, { useState } from 'react';

type Props = {
  busy: boolean;
  profileId: string | null;
  onDiscover: (profileId: string, companyName: string, companyWebsite: string) => Promise<void>;
};

export function CompanyDiscovery({busy, profileId, onDiscover}: Props) {
  const [companyName, setCompanyName] = useState('');
  const [companyWebsite, setCompanyWebsite] = useState('');
  const disabled = busy || !profileId;
  return <section className="panel" aria-labelledby="company-discovery-heading">
    <h2 id="company-discovery-heading">Add a company to look for jobs</h2>
    <p>We inspect public pages only and honor the site’s access rules. The website you provide stays unverified until supported evidence confirms it.</p>
    <p className="muted">Supported job feeds can be imported for this company. Other recruiting systems may need review before they can be used.</p>
    {!profileId && <p role="status">Select a profile before starting company discovery.</p>}
    <form onSubmit={event => {
      event.preventDefault();
      if (profileId) void onDiscover(profileId, companyName.trim(), companyWebsite.trim());
    }}>
      <div className="two-col">
        <label>Company name<input required disabled={disabled} maxLength={200} value={companyName} onChange={event => setCompanyName(event.target.value)} /></label>
        <label>Company website (HTTPS)<input required disabled={disabled} type="url" pattern="https://.*" maxLength={2000} placeholder="https://example.com" value={companyWebsite} onChange={event => setCompanyWebsite(event.target.value)} /></label>
      </div>
      <button className="primary" type="submit" disabled={disabled}>Discover company jobs</button>
    </form>
  </section>;
}
