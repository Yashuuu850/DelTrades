import React from 'react';

export default class ErrorBoundary extends React.Component {
  constructor(props) {
    super(props);
    this.state = { error: null };
  }

  static getDerivedStateFromError(error) {
    return { error };
  }

  componentDidCatch(error) {
    console.error('Dashboard render failed:', error);
  }

  render() {
    if (this.state.error) {
      return <main style={{minHeight:'100vh',background:'#080c12',color:'#e7edf4',fontFamily:'system-ui',padding:'48px',boxSizing:'border-box'}}>
        <h1 style={{fontSize:'22px'}}>Dashboard failed to render</h1>
        <p style={{color:'#aeb9c6'}}>Copy this error and send it to support:</p>
        <pre style={{whiteSpace:'pre-wrap',maxWidth:'900px',background:'#171c24',padding:'16px',borderRadius:'8px',color:'#ff9b9b'}}>{this.state.error.stack || this.state.error.message}</pre>
        <button style={{padding:'9px 14px',background:'#24332f',color:'#dceee8',border:'1px solid #3c6959',borderRadius:'6px'}} onClick={()=>location.reload()}>Reload dashboard</button>
      </main>;
    }
    return this.props.children;
  }
}
