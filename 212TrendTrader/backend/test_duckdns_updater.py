import io
import unittest
from urllib.parse import urlsplit,parse_qs
import duckdns_updater as d

class Response(io.BytesIO):pass
class Opener:
    def __init__(self,ip='34.134.36.179',result='OK'):self.ip=ip;self.result=result;self.calls=[]
    def open(self,request,timeout):
        self.calls.append(request)
        return Response((self.ip if request.full_url==d.METADATA else self.result).encode())

class DnsTests(unittest.TestCase):
    def setUp(self):self.config={'domain':d.DOMAIN,'token':'00000000-0000-0000-0000-000000000001'}
    def test_current_address_does_not_need_provider_write(self):
        opener=Opener();value=d.sync(self.config,opener,lambda host:'34.134.36.179')
        self.assertEqual(value['status'],'already_current');self.assertEqual(len(opener.calls),1)
    def test_changed_ip_updates_only_the_owned_domain(self):
        opener=Opener();value=d.sync(self.config,opener,lambda host:'34.45.135.193')
        self.assertEqual(value['status'],'update_accepted')
        target=urlsplit(opener.calls[-1].full_url);query=parse_qs(target.query)
        self.assertEqual((target.scheme,target.hostname,target.path),('https','www.duckdns.org','/update'))
        self.assertEqual(query['domains'],[d.DOMAIN]);self.assertEqual(query['ip'],['34.134.36.179'])
        self.assertNotIn(self.config['token'],str(value))
    def test_missing_dns_can_be_repaired(self):
        def missing(host):raise OSError()
        self.assertEqual(d.sync(self.config,Opener(),missing)['status'],'update_accepted')
    def test_provider_rejection_is_not_reported_as_success(self):
        with self.assertRaises(d.UpdateError):d.sync(self.config,Opener(result='KO'),lambda host:'1.1.1.1')
    def test_private_ip_and_other_domains_are_rejected(self):
        with self.assertRaises(d.UpdateError):d.sync(self.config,Opener(ip='10.0.0.1'),lambda host:'1.1.1.1')
        with self.assertRaises(d.UpdateError):d.sync(dict(self.config,domain='other'),Opener(),lambda host:'1.1.1.1')
    def test_redirects_are_refused(self):
        with self.assertRaises(d.UpdateError):d.NoRedirects().redirect_request(None,None,None,None,None,None)

if __name__=='__main__':unittest.main()
